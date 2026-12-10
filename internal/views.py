
import base64
from collections import defaultdict
import hmac
import inspect
import io
import json
import re
from PIL import Image as Img
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.http import JsonResponse, QueryDict
from app.models import *
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.request import Request
from rest_framework.response import Response
from internal.models import Image
from utils import (
    ResponseWithCode,
    method_not_allowed,
    r200,
    r500,
    send_delete_transaction_mail,
    send_error_mail,
    send_event_unverification_mail,
    send_event_verification_mail,
)

MAX_ORGANIZER_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB


def _verify_internal_password(data):
    expected = settings.PASSWORD
    if not expected or not isinstance(expected, str):
        return ResponseWithCode({}, "Internal password is not configured", 500)
    if not isinstance(data, (dict, QueryDict)):
        return r500("Invalid or empty data received")
    password = data.get("password", None)
    if password is None or not isinstance(password, str) or not password:
        return ResponseWithCode({}, "password is missing", 401)
    if not hmac.compare_digest(password, expected):
        return ResponseWithCode({}, "Incorrect password", 403)
    return None


@api_view(['POST'])
@permission_classes([AllowAny])
def getAllUsers(request):
    auth_error = _verify_internal_password(request.data)
    if auth_error is not None:
        return auth_error

    data, valid = getUsersData()
    if valid:
        return ResponseWithCode({
            "data": data,
            "success": True
        }, "Data Fetched")
    else:
        return r500("Fetch failed")


def getUsersData():
    '''
    Returns a list of users
    '''
    try:
        users = (
            User.objects
            .select_related('profile', 'profile__instituteID', 'caprofile')
            .order_by('-date_joined')
        )
        allUsers = []
        for user in users:
            if not hasattr(user, 'profile'):
                continue
            profile: Profile = user.profile  # type:ignore
            caprofile: CAProfile | None = getattr(user, 'caprofile', None)
            institute = profile.instituteID
            userData = {
                "name": profile.username,
                "phone": profile.phone,
                "email": user.email,
                "gradyear": profile.gradYear,
                "stream": profile.stream,
                "joined": profile.joined.strftime("%d/%m/%Y, %H:%M:%S"),
                "verified": profile.verified,
                "college": "",
                "CA": "",
                "CAregistrations": "",
            }
            if institute:
                userData["college"] = institute.instiName
            if caprofile:
                userData["CA"] = caprofile.CACode
                userData["CAregistrations"] = caprofile.registration
            allUsers.append(userData)

        return allUsers, True
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], {"data": "GETUSERS"}, e)
        return [], False


@api_view(['POST'])
@permission_classes([AllowAny])
def verifyTR(request):
    '''
        send Event verified mail to the users
    '''
    if request.method == 'POST':
        data = request.data
        auth_error = _verify_internal_password(data)
        if auth_error is not None:
            return auth_error

        transaction_ids = data.get('transaction_ids', [])
        if not isinstance(transaction_ids, list) or any(not isinstance(t, str) for t in transaction_ids):
            return r500("transaction_ids must be a list of strings")

        failed_transactions = []

        for transaction_id in transaction_ids:
            try:
                with transaction.atomic():
                    tx = (
                        TransactionTable.objects
                        .select_for_update()
                        .select_related('CACode', 'user_id', 'event_id')
                        .get(transaction_id=transaction_id)
                    )
                    if tx.archived:
                        failed_transactions.append(f"{transaction_id}:  archived")
                        continue
                    if tx.verified:
                        failed_transactions.append(f"{transaction_id}:  already verified")
                        continue
                    tx.verified = True

                    user = tx.user_id
                    if user and tx.event_id:
                        if not send_event_verification_mail(
                            [user.email] + TransactionTable.deserialize_emails(tx.participants),
                            tx.transaction_id,
                            tx.event_id.name,
                        ):
                            failed_transactions.append(f"{transaction_id}:  email not sent")
                            transaction.set_rollback(True)
                            continue

                    if tx.CACode_id is not None:
                        CAProfile.objects.filter(pk=tx.CACode_id).update(
                            registration=F('registration') + 1
                        )
                    tx.save()
            except TransactionTable.DoesNotExist:
                failed_transactions.append(f"{transaction_id}:  Does Not Exists")
            except Exception as e:
                send_error_mail(inspect.stack()[0][3], {"event": "verify:" + str(transaction_ids)}, e)
                failed_transactions.append(f"{transaction_id}:  {e}")

        return ResponseWithCode({
            'success': True,
            'failed_transactions': failed_transactions
        }, "Success")


@api_view(['POST'])
@permission_classes([AllowAny])
def unverifyTRs(request):
    '''
        send Event unverified mail to the users
    '''
    if request.method == 'POST':
        data = request.data
        auth_error = _verify_internal_password(data)
        if auth_error is not None:
            return auth_error

        transaction_ids = data.get('transaction_ids', [])
        if not isinstance(transaction_ids, list) or any(not isinstance(t, str) for t in transaction_ids):
            return r500("transaction_ids must be a list of strings")

        failed_transactions = []

        for transaction_id in transaction_ids:
            try:
                with transaction.atomic():
                    tx = (
                        TransactionTable.objects
                        .select_for_update()
                        .select_related('CACode', 'user_id', 'event_id')
                        .get(transaction_id=transaction_id)
                    )
                    if tx.archived:
                        failed_transactions.append(f"{transaction_id}:  already archived")
                        continue

                    was_verified = tx.verified
                    tx.verified = False
                    tx.archived = True

                    user = tx.user_id
                    if user and tx.event_id:
                        if not send_event_unverification_mail(
                            [user.email] + TransactionTable.deserialize_emails(tx.participants),
                            tx.transaction_id,
                            tx.event_id.name,
                        ):
                            failed_transactions.append(f"{transaction_id}:  email not sent")
                            transaction.set_rollback(True)
                            continue

                    if was_verified and tx.CACode_id is not None:
                        CAProfile.objects.filter(pk=tx.CACode_id, registration__gt=0).update(
                            registration=F('registration') - 1
                        )
                    tx.save()
            except TransactionTable.DoesNotExist:
                failed_transactions.append(f"{transaction_id}:  does not exists")
            except Exception as e:
                send_error_mail(inspect.stack()[0][3], {"event": "unverify:" + str(transaction_ids)}, e)
                failed_transactions.append(f"{transaction_id}:  {e}")

        return ResponseWithCode({
            'success': True,
            'failed_transactions': failed_transactions
        }, "Success")


@api_view(['GET'])
@permission_classes([IsAdminUser])
def unverifTR(request):
    try:
        transaction_ids = []
        transactions = TransactionTable.objects.filter(verified=False, archived=False)
        for tx in transactions:
            transaction_ids.append(tx.transaction_id)
        return JsonResponse({
            'status': 'success',
            'unverified_transactions': transaction_ids
        })
    except Exception:
        return r500("Opps!! Unable to complete the request!!!")


@api_view(['POST'])
@permission_classes([IsAdminUser])
def cancelTR(request):
    try:
        data = request.data
        transaction_notfound = []
        for item in data:
            transaction_id = item.get('transaction_id')
            email = item.get('email')
            tx = TransactionTable.objects.select_related('event_id').get(transaction_id=transaction_id)
            if tx is not None:
                event_name = tx.event_id.name if tx.event_id else "Event"
                tx.delete()
                send_delete_transaction_mail(email, event_name)
            else:
                transaction_notfound.append(transaction_id)
        if len(transaction_notfound) == 0:
            return JsonResponse({
                'success': True,
                'message': 'All mails sent'
            })
        else:
            return JsonResponse({
                'success': False,
                'message': 'Some ids were not found',
                'transaction_notfound': transaction_notfound
            })
    except TransactionTable.DoesNotExist:
        return JsonResponse({
            'success': False,
            'error': 'Transaction not found'
        }, status=404)
    except Exception:
        return JsonResponse({
            'success': False,
            'error': 'Invalid request'
        }, status=400)


@api_view(['POST'])
@permission_classes([AllowAny])
def addEvent(request: Request):
    try:
        data = request.data
        if data is None or not isinstance(data, (dict, QueryDict)):
            return r500("Please send some info about the event")

        auth_error = _verify_internal_password(data)
        if auth_error is not None:
            return auth_error

        eventId = data.get("eventId", None)
        if eventId is None or not isinstance(eventId, str) or len(eventId.strip()) < 3:
            return r500("Event Id is missing or invalid")
        eventId = eventId.strip()

        name = data.get("name", None)
        if name is None or not isinstance(name, str) or not name.strip():
            return r500("Event name is missing")
        fee = data.get("fee", None)
        if fee is None:
            return r500("Event fees is missing")
        minMember = data.get("minMember", None)
        if minMember is None:
            return r500("minMember is missing")
        maxMember = data.get("maxMember", None)
        if maxMember is None:
            return r500("maxMember is missing")
        isTeam = data.get("isTeam", None)
        if isTeam is None:
            return r500("isTeam is missing")
        markdown = data.get("markdown", None)
        if markdown is None:
            return r500("markdown is missing")
        image_url = data.get("image_url", None)
        if image_url is None:
            return r500("image_url is missing")
        dt_organizers: list | None = data.get("organizers", None)
        if dt_organizers is None or not isinstance(dt_organizers, list):
            return r500("organizers is missing")
        dt_tags: list | None = data.get("tags", None)
        if dt_tags is None or not isinstance(dt_tags, list):
            return r500("tags is missing")

        if name.lower() in ["tutorial", "tutorial_event"]:
            return r500('Cannot Edit Tutorial')

        try:
            dt_fee = int(fee)
            dt_min = int(minMember)
            dt_max = int(maxMember)
        except (ValueError, TypeError):
            return r500("fee, minMember, and maxMember must be valid integers")

        if dt_fee < 0:
            return r500("fee cannot be negative")
        if dt_min < 1:
            return r500("minMember must be at least 1")
        if dt_min > dt_max:
            return r500("minMember cannot exceed maxMember")

        if isinstance(isTeam, str):
            dt_is_team = isTeam.strip().lower() == "true"
        else:
            dt_is_team = bool(isTeam)

        if dt_fee == 0:
            eventId = f'{eventId[0]}F{eventId[2:]}'
        else:
            eventId = f'{eventId[0]}P{eventId[2:]}'

        if Event.objects.filter(event_id=eventId).exists():
            return r500(f"Event with ID {eventId} already exists")

        with transaction.atomic():
            organisers = [o[0] for o in dt_organizers]
            org_err = update_organizers(dt_organizers)
            if org_err is not None:
                transaction.set_rollback(True)
                return org_err

            Event.objects.create(
                event_id=eventId,
                name=name,
                fee=dt_fee,
                minMember=dt_min,
                maxMember=dt_max,
                isTeam=dt_is_team,
                markdown=markdown,
                tags=TransactionTable.serialise_emails(dt_tags),
                image_url=image_url,
                organizers=TransactionTable.serialise_emails(organisers),
            )
        return r200("Event saved successfully")

    except IntegrityError:
        return r500("Event already exists")
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return r500("Error saving event")


@api_view(['POST'])
@permission_classes([AllowAny])
def get_event_data(request):
    if request.method != 'POST':
        return method_not_allowed()

    try:
        data = request.data
        if data is None or not isinstance(data, (dict, QueryDict)):
            return r500("invalid form")

        auth_error = _verify_internal_password(data)
        if auth_error is not None:
            return auth_error

        if 'id' in data and isinstance(data["id"], str):
            event_id = data["id"]
        else:
            return r500("Send an eventID")

        try:
            event = Event.objects.get(event_id=event_id)
        except Event.DoesNotExist:
            return r500(f"Invalid Event ID = {event_id}")
        return ResponseWithCode({
            "success": True,
            "eventId": event_id,
            "name": event.name,
            "fee": event.fee,
            "minMember": event.minMember,
            "maxMember": event.maxMember,
            "isTeam": event.isTeam,
            "markdown": event.markdown,
            "image_url": event.image_url,
            "organizers": TransactionTable.deserialize_emails(event.organizers),
            "tags": event.tags.split(','),
        }, "Data fetched")
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return r500("Something Bad Happened")


@api_view(['POST'])
@permission_classes([AllowAny])
def get_image_data(request):
    if request.method != 'POST':
        return method_not_allowed()

    try:
        data = request.data
        if data is None or not isinstance(data, (dict, QueryDict)):
            return r500("invalid form")

        auth_error = _verify_internal_password(data)
        if auth_error is not None:
            return auth_error

        if 'name' in data and isinstance(data["name"], str) and data["name"].strip():
            image_name = data["name"]
        else:
            return r500("Send a name")

        image = Image.objects.filter(name=image_name).first()
        if image is None or not image.image:
            return r500(f"Invalid image name = {image_name}")

        base64_data = base64.b64encode(bytes(image.image)).decode('utf-8')
        return ResponseWithCode({
            "success": True,
            "image": base64_data,
            "name": image.name,
        }, "Data fetched")
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return r500("Something Bad Happened")


@api_view(['POST'])
@permission_classes([AllowAny])
def get_next_id(request):
    if request.method != 'POST':
        return method_not_allowed()

    try:
        data = request.data
        if data is None or not isinstance(data, (dict, QueryDict)):
            return r500("invalid form")

        auth_error = _verify_internal_password(data)
        if auth_error is not None:
            return auth_error

        if 'type' in data and isinstance(data["type"], str):
            event_type = data["type"]
        else:
            return r500("Send a type")

        if event_type not in ["Workshop", "Informal", "Technical", "Cultural"]:
            return r500(f"Invalid Event type : {event_type}")

        number = 0
        events = Event.objects.filter(event_id__startswith=event_type[0]).values('event_id')

        if events.exists():
            event_ids = []
            for event in events:
                eid = event['event_id']
                match = re.match(r'^[A-Za-z]{2}(\d+)(?:_\d+)?$', eid)
                if match:
                    event_ids.append(int(match.group(1)))
            if event_ids:
                number = max(event_ids)
        number += 1

        return ResponseWithCode({
            "success": True,
            "data": number
        }, "Data fetched")
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return r500("Something Bad Happened")


@api_view(['POST'])
@permission_classes([AllowAny])
def allEvents(request: Request):
    try:
        data = request.data
        auth_error = _verify_internal_password(data)
        if auth_error is not None:
            return auth_error

        events = Event.objects.only("name", "event_id", "tags")
        res = []
        for event in events:
            res.append({
                "name": event.name,
                "eventId": event.event_id,
                "tags": event.tags.split(',')
            })

        return ResponseWithCode({
            "data": res
        }, "events fetchted")
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return r500("Error fetching events")


@api_view(['POST'])
@permission_classes([AllowAny])
def allImages(request: Request):
    try:
        data = request.data
        auth_error = _verify_internal_password(data)
        if auth_error is not None:
            return auth_error

        images = Image.objects.all()
        res = []
        for image in images:
            if not image.image:
                continue
            try:
                base64_data = base64.b64encode(bytes(image.image)).decode('utf-8')
            except Exception as encode_error:
                send_error_mail(inspect.stack()[0][3], request.data, encode_error)
                continue
            res.append({
                "name": image.name,
                "image": base64_data
            })

        return ResponseWithCode({
            "data": res
        }, "Events fetched successfully")
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return r500("Error fetching images")


@api_view(['POST'])
@permission_classes([AllowAny])
def allImagesInfo(request: Request):
    try:
        data = request.data
        auth_error = _verify_internal_password(data)
        if auth_error is not None:
            return auth_error

        images = Image.objects.only("name")
        res = [image.name for image in images]

        return ResponseWithCode({
            "data": res
        }, "Events fetched successfully")
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return r500("Error fetching image info")


def update_organizers(dt_organizers):
    for item in dt_organizers:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return r500("Invalid organizer entry format")
        name, buffer_data = item
        if not isinstance(name, str) or not name.strip() or not isinstance(buffer_data, dict):
            return r500("Invalid organizer name or data")

        old_name = buffer_data.get('old_name', '')
        buffer = buffer_data.get('buffer', '')
        buffer_binary = None

        if buffer != "":
            if not isinstance(buffer, dict) or not isinstance(buffer.get('data'), list):
                return r500(f"Invalid image buffer format for {name}")
            raw_bytes = buffer['data']
            if len(raw_bytes) > MAX_ORGANIZER_IMAGE_BYTES:
                return r500(f"Image for {name} exceeds maximum allowed size")
            try:
                buffer_binary = bytes(raw_bytes)
                image_pil = Img.open(io.BytesIO(buffer_binary))
                image_pil.verify()
                image_pil = Img.open(io.BytesIO(buffer_binary))
                output_image = io.BytesIO()
                image_pil.save(output_image, format='WEBP')
                buffer_binary = output_image.getvalue()
            except Exception:
                return r500(f"Invalid or unsupported image file for {name}")

        if old_name != "":
            old_image = Image.objects.filter(name=old_name).first()
            if old_image is None:
                if buffer == "":
                    return r500(f"{old_name}'s image does not exists with us. Please reupload with overwrite 'On' .")
                old_image = Image(name=name, image=buffer_binary)

            if old_name.lower() != name.lower():
                prev_image = Image.objects.filter(name=old_name).first()
                if prev_image is not None:
                    prev_image.delete()
                old_image.name = name

            if buffer != "":
                old_image.image = buffer_binary

            old_image.save()
        else:
            if buffer_binary is None:
                return r500(f"Image buffer required for new organizer {name}")
            new_image = Image.objects.filter(name=name).first()
            if new_image is None:
                new_image = Image(name=name, image=buffer_binary)
            else:
                new_image.image = buffer_binary
            new_image.save()
    return None


@api_view(["POST"])
@permission_classes([AllowAny])
def updateEvent(request: Request):
    try:
        data = request.data
        if not isinstance(data, (dict, QueryDict)):
            return r500("Empty Data recieved")

        auth_error = _verify_internal_password(data)
        if auth_error is not None:
            return auth_error

        dt_eventId = data.get("eventId")
        if dt_eventId is None or not isinstance(dt_eventId, str):
            return r500('Please provide an eventId')
        dt_name = data.get("name")
        dt_fee = data.get("fee")
        dt_minMember = data.get("minMember")
        dt_maxMember = data.get("maxMember")
        dt_isTeam = data.get("isTeam")
        dt_markdown = data.get("markdown")
        dt_image_url = data.get("image_url")
        dt_organizers = data.get("organizers")
        dt_tags = data.get("tags")

        if dt_eventId in ["TF01", "WF01"]:
            return r500('Cannot Edit Tutorial')

        event = Event.objects.filter(event_id=dt_eventId).first()
        if event is None:
            return r500(f'No event found with eventId {dt_eventId}')

        try:
            new_fee = int(dt_fee) if dt_fee is not None else event.fee
            new_min = int(dt_minMember) if dt_minMember is not None else event.minMember
            new_max = int(dt_maxMember) if dt_maxMember is not None else event.maxMember
        except (ValueError, TypeError):
            return r500("fee, minMember, and maxMember must be valid integers")

        if new_fee < 0:
            return r500("fee cannot be negative")
        if new_min < 1:
            return r500("minMember must be at least 1")
        if new_min > new_max:
            return r500(f"provided minMembers:{new_min} cannot exceed maxMembers: {new_max}")

        new_event_id = event.event_id
        if dt_fee is not None and len(event.event_id) >= 3:
            if new_fee == 0 and event.event_id[1] == 'P':
                new_event_id = f'{event.event_id[0]}F{event.event_id[2:]}'
            elif new_fee != 0 and event.event_id[1] == 'F':
                new_event_id = f'{event.event_id[0]}P{event.event_id[2:]}'

        if new_event_id != event.event_id and Event.objects.filter(event_id=new_event_id).exists():
            return r500(f"Cannot rename event to {new_event_id}: ID already exists")

        with transaction.atomic():
            if dt_name is not None and dt_name != "":
                event.name = dt_name
            event.fee = new_fee
            event.minMember = new_min
            event.maxMember = new_max
            if dt_isTeam is not None:
                if isinstance(dt_isTeam, str):
                    event.isTeam = dt_isTeam.strip().lower() == "true"
                else:
                    event.isTeam = bool(dt_isTeam)
            if dt_markdown is not None:
                event.markdown = dt_markdown
            if dt_image_url is not None:
                event.image_url = dt_image_url
            if dt_organizers is not None:
                if not isinstance(dt_organizers, list):
                    return r500("organizers must be a list")
                organisers = [o[0] for o in dt_organizers]
                org_err = update_organizers(dt_organizers)
                if org_err is not None:
                    transaction.set_rollback(True)
                    return org_err
                event.organizers = TransactionTable.serialise_emails(organisers)
            if dt_tags is not None:
                if not isinstance(dt_tags, list):
                    return r500("tags must be a list")
                event.tags = TransactionTable.serialise_emails(dt_tags)

            if new_event_id != event.event_id:
                old_event_id = event.event_id
                Event.objects.create(
                    event_id=new_event_id,
                    name=event.name,
                    fee=event.fee,
                    minMember=event.minMember,
                    maxMember=event.maxMember,
                    isTeam=event.isTeam,
                    markdown=event.markdown,
                    organizers=event.organizers,
                    image_url=event.image_url,
                    tags=event.tags,
                )
                TransactionTable.objects.filter(event_id_id=old_event_id).update(event_id_id=new_event_id)
                Event.objects.filter(event_id=old_event_id).delete()
            else:
                event.save()

        return r200("Event Updated")
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return r500("Error updating event")


@api_view(['POST'])
@permission_classes([AllowAny])
def display_sheet(request: Request):
    '''
    Returns the
    participants of all events in json
    '''
    auth_error = _verify_internal_password(request.data)
    if auth_error is not None:
        return auth_error

    data, valid = getDataFromID()
    if valid:
        return ResponseWithCode({
            "data": data,
            "success": True
        }, "Data Fetched")
    else:
        return r500("Fetch failed")


def getDataFromID() -> tuple[dict, bool]:
    '''
    Returns all non-archived transactions grouped by event with participant details.
    '''
    try:
        teamlst = list(
            TransactionTable.objects
            .filter(archived=False)
            .select_related('event_id', 'user_id', 'user_id__profile', 'CACode')
        )

        all_part_emails = set()
        for team in teamlst:
            for part in team.get_participants():
                if part:
                    all_part_emails.add(part)

        users_by_username = {
            u.username: u
            for u in User.objects.filter(username__in=all_part_emails).select_related('profile')
        }

        allEvents = defaultdict(list)

        for team in teamlst:
            partis = team.get_participants()
            CACode = team.CACode.CACode if team.CACode else None

            lead_name = "Unknown"
            lead_email = ""
            lead_phone = ""
            if team.user_id is not None:
                lead_email = team.user_id.email
                lead_profile = getattr(team.user_id, 'profile', None)
                if lead_profile is not None:
                    lead_name = lead_profile.username
                    lead_phone = lead_profile.phone

            payment = {
                "name": lead_name,
                "transId": team.transaction_id,
                "amount": team.total_fee,
                "CA": CACode,
                "parts": len(partis) + 1,
                "verified": team.verified,
                "coupon": team.coupon
            }
            members = []
            if team.user_id is not None:
                members.append({
                    "name": lead_name,
                    "email": lead_email,
                    "phone": lead_phone,
                })
            for part in partis:
                if part == "":
                    continue
                user = users_by_username.get(part)
                prof = getattr(user, 'profile', None) if user is not None else None
                if prof is not None:
                    members.append({
                        "name": prof.username,
                        "email": part,
                        "phone": prof.phone,
                    })
                else:
                    members.append({
                        "name": "******",
                        "email": part,
                        "phone": "********"
                    })
            if team.event_id:
                allEvents[team.event_id.event_id + ":" + team.event_id.name].append({
                    "members": members,
                    "payment": payment
                })
            else:
                allEvents["Deleted Events"].append({
                    "members": members,
                    "payment": payment
                })

        return allEvents, True
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], {"event": "GETEVENTS"}, e)
        return {}, False
