import re
import time
from django.conf import settings
from django.db import transaction
from django.forms import ValidationError
from django.http import QueryDict
from django.shortcuts import redirect
from rest_framework.request import Request
from django.contrib.auth.models import User
from django.core.validators import validate_email
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated

from rest_framework.response import Response 
from django.core.mail import send_mail
from django.contrib.auth.models import AnonymousUser
from django.core.signing import SignatureExpired,BadSignature

from utils import (
    CLOSED_REGISTRATIONS,
    ResponseWithCode,
    _password_fingerprint,
    get_email_from_token,
    get_email_from_verification_token,
    get_password_reset_token,
    get_profile_data,
    get_profile_events,
    get_verification_token,
    has_duplicate,
    is_iitpkd_email,
    method_not_allowed,
    r500,
    send_error_mail,
    send_event_registration_mail,
    send_forget_password_mail,
    send_user_verification_mail,
)
from .models import EMAIL_SEPARATOR, Institute, Profile, TransactionTable,Event,CAProfile,UserRegistrations
from django.db.utils import IntegrityError
from django.utils.datastructures import MultiValueDictKeyError
import inspect
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from rest_framework_simplejwt.views import TokenObtainPairView


TokenSerializer = TokenObtainPairSerializer()

class _EmailDeliveryError(Exception):
    pass

def is_valid_string(s, pattern):
        return bool(re.match(pattern, s))
        
def validateSignUpData(data: QueryDict | dict):
    username = data.get('username', '')
    email = data.get('email', '')
    pass1 = data.get('password', '')
    phone = data.get('phone', '')
    insti_name = data.get('college', '')
    gradyear = data.get('gradyear', '')
    insti_type = data.get('institype', '')
    stream = data.get('stream', '')

    if not isinstance(username, str):
        return False, "Wrong Username format: must be str"
    username = username.strip()

    if not isinstance(email, str):
        return False, "Invalid Email provided"
    email = email.strip()

    if not isinstance(pass1, str):
        return False, "Password must be a string"

    if not isinstance(phone, str):
        return False, "Wrong Phone Format"

    if not isinstance(insti_type, str):
        return False, "Invalid institute type"

    valid = False
    message = ""

    try:
        validate_email(email)
    except ValidationError:
        return False, "Invalid Email provided"
    
    if not (1 <= len(username) <= 25):
        message = "Wrong Username format: Username must be between 1 and 25 characters"
    elif not is_valid_string(username, r"^[a-zA-Z0-9_\s]+$"):
        message = "Wrong Username format: can contain only {a-z, A-Z, 0-9, _, space}"
    elif not email:
        message = "Email cannot be empty"
    elif not phone.isdigit():
        message = "Wrong Phone Format"
    elif len(phone) != 10:
        message = "Phone Number must be of length: 10"
    elif len(pass1) < 8:
        message = "Password must be at least 8 characters"
    elif not is_valid_string(pass1, r"^[a-zA-Z0-9_@]+$"):
        message = "Password can contain only {a-z, A-Z, 0-9, _,@}"
    elif insti_type and insti_type != "neither":
        if not isinstance(insti_name, str) or not insti_name:
            message = "Institute Name is required"
        elif len(insti_name) > 100:
            message = "Institute Name must be at most 100 characters"
        elif not is_valid_string(insti_name, r"^[a-zA-Z0-9_\s\.,\-]+$"):
            message = "Institute Name can contain only {a-z, A-Z, 0-9, _, space, .}"
        elif isinstance(gradyear, bool) or (isinstance(gradyear, str) and (not gradyear or not gradyear.isdigit())) or (not isinstance(gradyear, (str, int))):
            message = "GradYear required and must be numeric"
        elif insti_type == "college":
            if not isinstance(stream, str) or not stream:
                message = "Please specify your degree"
            elif len(stream) > 100:
                message = "Degree must be at most 100 characters"
            elif not is_valid_string(stream, r"^[a-zA-Z0-9_\s\.\-,]+$"):
                message = "Degree can contain only {a-z, A-Z, 0-9, _, space, .}"
            else:
                valid = True
        else:
            valid = True
    else:
        if isinstance(gradyear, bool) or (isinstance(gradyear, str) and gradyear != "" and not gradyear.isdigit()) or (gradyear != "" and not isinstance(gradyear, (str, int))):
            message = "GradYear must be numeric"
        else:
            valid = True

    return valid, message


@api_view(['POST'])
@permission_classes([AllowAny])
def signup(request:Request):
    '''
        Registers a User to the database
    '''
    if request.method != 'POST':
        return method_not_allowed()

    try:
        # Retreiving all data
        data = request.data
        if (not data) or not isinstance(data,(dict,QueryDict)):
            return r500("Data not provided")

        username = data.get('username',None) 
        email = data.get('email',None) 
        password = data.get('password',None) 
        phone = data.get('phone',None) 
        college = data.get('college',None) 
        gradyear = data.get('gradyear',None) 
        institype = data.get('institype',None) 
        stream = data.get('stream',None) 
        if username is None:
            return r500("username required")
        elif email is None:
            return r500("email required")
        elif password is None:
            return r500("password required")
        elif phone is None:
            return r500("phone required")
        elif gradyear is None:
            return r500("gradyear required")
        elif institype is None:
            return r500("institype required")

        if not isinstance(username, str) or not isinstance(email, str):
            return r500("Invalid username or email format")

        username = username.strip()
        email = email.strip()
        
        try:
            valid,message = validateSignUpData(data)  
            if not valid:
                return r500(message)
        except (MultiValueDictKeyError,ValueError,KeyError):
            return r500("Data received does not contains all the required fields")

        gradyear_int = int(gradyear) if gradyear != "" else 0

        # Checking if User already exists (case-insensitive)
        if User.objects.filter(username__iexact=email).exists():
            return ResponseWithCode({
                "success":False,
                "username":username
            },
            "Email already registered",400)

        try:
            with transaction.atomic():
                if institype != "neither":
                    institute = Institute.objects.filter(instiName=college, institutionType=institype).first()
                    if institute is None:
                        institute = Institute.objects.create(instiName=college, institutionType=institype)
                else:
                    institute = Institute.objects.filter(instiName='NoInsti', institutionType=institype).first()
                    if institute is None:
                        institute = Institute.objects.create(instiName='NoInsti', institutionType=institype)

                new_user = User(username=email, email=email)
                new_user.set_password(password)
                new_user.is_active = True
                new_user.save()

                Profile.objects.create(
                    username=username,
                    user=new_user,
                    phone=phone,
                    instituteID=institute,
                    gradYear=gradyear_int,
                    stream=stream,
                    verified=False,
                )

                user_registration = UserRegistrations.objects.select_for_update().filter(email=email).first()
                if user_registration is not None:
                    user_registration.user = new_user
                    user_registration.save()
                else:
                    UserRegistrations.objects.create(
                        user=new_user,
                        email=email,
                        transactionIds="",
                    )

                token = get_verification_token(email)
                if not send_user_verification_mail(email, token):
                    raise _EmailDeliveryError(f"Unable to send verification email to {email}")

            return ResponseWithCode({
                "success":True,
                "username":username
            },"We have sent an verification request to your email. Please verify the registration.")

        except _EmailDeliveryError:
            send_error_mail(inspect.stack()[0][3], request.data, f"Unable to send verification email. {email}")
            return r500(f"Unable to send verification email to {email}. Please check the email or re-try after sometime.")
        except IntegrityError:
            return r500("User already exists. Try something different.")
        except Exception as e:
            send_error_mail(inspect.stack()[0][3], request.data, e)
            return r500("Something failed")

    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return r500("Something Bad Happened")

# @api_view(['POST'])
# def signup(request:Request):
#     '''
#         Registers a User to the database
#     '''
#     if request.method != 'POST':
#         return method_not_allowed()

#     # Initialize variables at the top to avoid NameError during cleanup
#     new_user = None
#     user_registration = None
#     user_profile = None

#     try:
#         # Retreiving all data
#         data = request.data
#         if (not data) or not isinstance(data,(dict,QueryDict)):
#             return r500("Data not provided")

#         username = data.get('username',None) 
#         email = data.get('email',None) 
#         password = data.get('password',None) 
#         phone = data.get('phone',None) 
#         college = data.get('college',None) 
#         gradyear = data.get('gradyear',None) 
#         institype = data.get('institype',None) 
#         stream = data.get('stream',None) 
#         if username is None:
#             return r500("username required")
#         elif email is None:
#             return r500("email required")
#         elif password is None:
#             return r500("password required")
#         elif phone is None:
#             return r500("phone required")
#         elif gradyear is None:
#             return r500("gradyear required")
#         elif institype is None:
#             return r500("institype required")
#         username = username.strip()
        
#         try:
#             valid,message = validateSignUpData(data)  
#             if not valid:
#                 return r500(message)
#         except (MultiValueDictKeyError, ValueError, KeyError):  # ✅ FIXED: Use tuple
#             return r500("Data received does not contains all the required fields")

        
#         # Checking if User already exists
#         try:
#             User.objects.get(username=email)
#             return ResponseWithCode({
#                 "success":False,
#                 "username":username
#             },
#             "Email already registered",400)
#         except User.DoesNotExist:
#             try:
#                 new_user = User(username=email,email = email)
#                 new_user.set_password(password)
#                 new_user.is_active = True
#             except IntegrityError as e:
#                 return r500('Email already exists')
            
#             try:
#                 # creates or gets the InstituteId
#                 if institype != "neither":
#                     institute = Institute.objects.get_or_create(instiName=college, institutionType=institype)[0]
#                 else:
#                     institute = Institute.objects.get_or_create(instiName='NoInsti', institutionType=institype)[0]
#                 institute.save()
                
#                 new_user.save()
#                 user_profile = Profile(username=username, 
#                                     user=new_user,
#                                     phone=phone,
#                                     instituteID=institute,
#                                     gradYear=gradyear,
#                                     stream=stream,
#                                     verified = False)
                
#                 user_profile.save()

#                 user_registration = UserRegistrations.objects.filter(email = email).first()
#                 if user_registration is not None:
#                     user_registration.user = new_user
#                     user_registration.save()
#                 else:
#                     user_registration = UserRegistrations.objects.create(
#                         user = new_user,
#                         email = email,
#                         transactionIds =""
#                     )

#                 token = get_forget_token(email)
#                 if not send_user_verification_mail(email,token):
#                     if new_user:
#                         new_user.delete()
#                     if user_registration:
#                         user_registration.delete()
#                     if user_profile:
#                         user_profile.delete()
#                     send_error_mail(inspect.stack()[0][3], request.data, f"Unable to send verification email. {data}")  
#                     return r500(f"Unable to send verification email to {email}. Please check the email or re-try after sometime.")

#                 return ResponseWithCode({
#                     "success":True,
#                     "username":username
#                 },"We have sent an verification request to your email. Please verify the registration.")
            
#             except IntegrityError as e:
#                 if new_user:
#                     new_user.delete()
#                 if user_registration:
#                     user_registration.delete()
#                 if user_profile:
#                     user_profile.delete()
#                 return r500("User already exists. Try something different.")
            
#             except Exception as e:
#                 if new_user:
#                     new_user.delete()
#                 if user_registration:
#                     user_registration.delete()
#                 if user_profile:
#                     user_profile.delete()
#                 send_error_mail(inspect.stack()[0][3], request.data, e)  
#                 return r500(f"Something failed: {e}")  # ✅ FIXED: Added return

#     except Exception as e:
#         print(e)
#         send_error_mail(inspect.stack()[0][3], request.data, e)
#         return r500("Something Bad Happened")
    

@api_view(['POST'])
@permission_classes([AllowAny])
def resend_verification(request:Request):
    try:
        data = request.data
        if not isinstance(data,(dict,QueryDict)):
            return r500("Data not sent")
        email = data.get('email',None) 
        if email is None or not isinstance(email, str):
            return r500("Email not received") 
        email = email.strip()
        
        new_user = User.objects.filter(username__iexact=email).first()
        if new_user is None:
            return r500("User Does not exists for given email. Please re-register.")

        if hasattr(new_user, 'profile') and new_user.profile.verified:
            return ResponseWithCode({
                "success": True,
            }, "Account is already verified.")

        token = get_verification_token(new_user.username)
        if not send_user_verification_mail(new_user.username, token):
            send_error_mail(inspect.stack()[0][3], request.data, f"Reverification: Unable to send verification email. {email}")  
            return r500("Unable to send verification email. Please re-try after sometime.")
        
        return ResponseWithCode({
            "success": True,
        },f"A new verification email has been sent to given email: {new_user.username}")
    
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return r500("Something Bad Happened")



@api_view(['POST'])
@permission_classes([AllowAny])
def ForgetPassword(request:Request):
    '''
        Reset Password

    '''
    if request.method != 'POST':
        return method_not_allowed()
    try:
        data = request.data
        if not isinstance(data,(dict,QueryDict)):
            return r500("Data not sent")
        email = data.get('email',None) 
        if email is None or not isinstance(email, str):
            return r500("Email not received") 
        email = email.strip()

        user = User.objects.filter(username__iexact=email).first()
        if user is None:
            return Response({
                'status': 404,
                'message': "No User found with this Email",
                "username": None
            },404)
        
        display_name = user.profile.username if hasattr(user, 'profile') else user.username
        
        token = get_password_reset_token(user)
        
        sent = send_forget_password_mail(user.username, token, display_name)
        if not sent:
            send_error_mail(inspect.stack()[0][3], request.data, f"Unable to send password reset email to {user.username}")
            return r500("Unable to send password reset email. Please try again later.")

        return ResponseWithCode({
            "success":True
        },"An email is sent")

    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return r500("Something Bad Happened")
    


@api_view(['POST'])
@permission_classes([AllowAny])
def ChangePassword(request:Request , token:str):
    '''
        Changes Password
    '''
    if request.method != 'POST':
        return method_not_allowed()
    
    try:
       
        data = request.data
        if not isinstance(data,(dict,QueryDict)):
            return r500("Data not sent")
        new_password = data.get('new_password',None) 
        if new_password is None or not isinstance(new_password, str):
            return r500("new_password not received") 
        new_password = new_password.strip()

        if len(new_password) < 8:
            return Response(
                {
                    "status": 400,
                    "message": "Password must be at least 8 characters",
                    "error": "Password must be at least 8 characters",
                },
                status=400
            )

        if not is_valid_string(
            new_password,
            r"^[a-zA-Z0-9_@\s\.]+$"
        ):
            return Response(
                {
                    "status": 400,
                    "message": "Password contains invalid characters",
                    "error": "Password contains invalid characters",
                },
                status=400
            )
        
        try:
            email, pwd_fp = get_email_from_token(token)
        except SignatureExpired:
            return Response(
                {"status": 401, "message": "Token expired", "error": "Token expired"},
                status=401,
            )
        except BadSignature:
            return r500("Invalid Token")
        
        user_obj = User.objects.filter(username = email).first()
        if user_obj is None:
            return r500("No user exists with this email.")

        if pwd_fp is not None and pwd_fp != _password_fingerprint(user_obj.password):
            return Response(
                {"status": 401, "message": "Token has already been used or is invalid", "error": "Token already used"},
                status=401,
            )
        
        user_obj.set_password(new_password)
        user_obj.save()
        return ResponseWithCode({
            "success":True,
        },"Password changed successfully",200)
    
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return Response({
                'status': 404,
                'message': "Invalid URL",
                "username": None
            },404)



class LoginTokenSerializer(TokenObtainPairSerializer):
    '''
        Logs the User into the website
        The access token expires in 5mins. So the frontend must store these 
        two values and send it in every request(We are trying to read it from the cookie itself).
        In every request except /register/ and /login/ , Following things will be constant
        {
            loggedIn: True / False  - If False, frontend must direct user to login first
            refreshed: (if the access token is refreshed) True- "In this case frontend must update the access cookie." 
                                                        : False-"No action needed from frontend"
            access: (if refreshed) ? The refreshed token : None;
        }

        NOTE FOR DEVS: This function must not use ResponseWithCode() 
        as this function just returns the data
    '''
    
    def validate(self, attrs):
        try:
            data = super().validate(attrs)
            user = self.user
            if hasattr(user,'profile'):
                user_profile:Profile = user.profile #type:ignore
            else:
                if user:
                    user.delete()
                return {
                    "status":400,
                    "success":False,
                    "message":"User authenticated but its Profile Doesn't Exists.\
                    User has been deleted.Please create a new Profile."
                }
            if not user_profile.verified:
                return {
                    "status":511,
                    "success":False,
                    "message":"Please verify you account first. We would have sent you an verification email to the provided email address."
                }
            
            return {
                "status": 200,
                'success' : True,
                'token' : data['access'],
                'username': user_profile.username,
                "message":"Logged in"
            }

        except AuthenticationFailed:
            return {
                "status":400,
                "success":False,
                "token":None,
                "username":None,
                "message":"Invalid Credentials"
            }
        # We will not handle any other Exception here, like except Exception as e,
        # Let any other exception raised by super.validate() be handled by django itself
   
class LoginUser(TokenObtainPairView):
    '''
        This is a serializer class. 
        Since this is a class in which only post method is defined hence other requests will be automatically refused
        by django. 
    '''
    permission_classes = [AllowAny]

    def post(self, request: Request, *args, **kwargs) -> Response:
        if not isinstance(request.data,(dict,QueryDict)):
            return r500("Data not sent")
        if (not request.data.__contains__("username")): 
            return ResponseWithCode({
                "success":False,
            },"Username Not given",400)
        
        if (not request.data.__contains__("password")): 
            return ResponseWithCode({
                "success":False,
            },"Password Not given",400)

        result = super().post(request, *args, **kwargs)
        if (result.data):
            result.status_code = (result.data['status'])
        return result

    serializer_class = LoginTokenSerializer
    

@api_view(['GET'])
@permission_classes([AllowAny])
def verifyUser(request:Request , token:str):
    '''
        Verifies user
    '''
    frontend_base = settings.FRONTEND_LINK.rstrip('/')
    try:
        
        try:
            email = get_email_from_verification_token(token)
        except SignatureExpired:
            actual_email = token.split(':')[0]
            new_token = get_verification_token(actual_email)
            send_user_verification_mail(actual_email, new_token)
            return redirect(f"{frontend_base}/login?verification=expired")
        except BadSignature:
            return redirect(f"{frontend_base}/login?verification=invalid")
        
        user_obj = User.objects.filter(username = email).first()
        if user_obj is None:
            return redirect(f"{frontend_base}/login?verification=missing")

        
        if (not hasattr(user_obj,'profile')):
            send_error_mail(inspect.stack()[0][3],{"event":"verifyUser"}, f"User exists but no profile...{user_obj.email}")
            if user_obj:
                user_obj.delete()
            return redirect(f"{frontend_base}/login?verification=missing")

        profile:Profile = user_obj.profile # type:ignore
        profile.verified = True
        profile.save()

        return redirect(f"{frontend_base}/login?verification=success")

    
    except Exception as e:
        send_error_mail(inspect.stack()[0][3],{"event":"verifyUser"}, e)
        return redirect(f"{frontend_base}/login?verification=error")
    
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def authenticated(request:Request):
    '''
        Authenticates, send the user info if getUser = True in the data body
        send the user events if getEvents = True in the data body
    '''
    if request.method != 'POST':
        return method_not_allowed()

    data = request.data
    if data is None or not isinstance(data,(dict,QueryDict)):
        return ResponseWithCode({"success":False},'Data not sent as Required',500)
    getUser = data.get("getUser",None)  
    getEvent = data.get("getEvents",None) 

    if getUser is None:
        return ResponseWithCode({"success":False},'getUser not sent.',500)

    if getEvent is None:
        return ResponseWithCode({"success":False},'getEvnt not sent.',500)

    try:
        user = request.user

        if not isinstance(user, AnonymousUser):
            try:
                user_profile = user.profile
            except Profile.DoesNotExist:
                return ResponseWithCode(
                    {"success": False},
                    "User profile does not exist",
                    404
                )

            user_data = {}
            user_events = []
            if getUser == True:
                user_data = get_profile_data(user_profile)
                ca_details = {
                    "CACode":"",
                    "registrations":-1
                }
                if hasattr(user,'caprofile'):
                    ca_details = {
                        "CACode":user.caprofile.CACode,
                        "registrations":user.caprofile.registration
                    }

                user_data.update(ca_details)

            if getEvent == True:
                user_events = get_profile_events(user)

            return ResponseWithCode({
                'success':True,
                'username':user_profile.username,
                'user_data': user_data,
                'user_events':user_events,
            },"Yes")
        else:
            # send_error_mail(inspect.stack()[0][3],request.data,e)
            return ResponseWithCode({
                "success":False,
            },"Login completed but User is Anonymous",500)
    
    except Exception as e:
        send_error_mail(inspect.stack()[0][3],request.data,e)
        print(e)
        return r500("some error occured. Reported to our developers")


def updateUserRegTable(tableObject:TransactionTable,participants:list[str],transactionId:str,event_id:str) -> tuple[str,list]:
        '''
        performs email validation
        checks if event have already regsitered by any of the participants
        '''
        AlreadyPresentIn = []
        AllUsers: list[UserRegistrations] = []
        for raw_participant in participants:
            if not isinstance(raw_participant, str):
                return "Following Email is invalid", [raw_participant]
            participant = raw_participant.strip()
            try:
                validate_email(participant)
            except ValidationError:
                return "Following Email is invalid", [participant]
            user_registration = UserRegistrations.objects.select_for_update().filter(email__iexact=participant).first()
            if user_registration is not None:
                trIds = TransactionTable.deserialize_emails(user_registration.transactionIds)
                for trId in trIds:
                    tr = TransactionTable.objects.filter(transaction_id=trId, archived=False).only("event_id").first()
                    if tr is not None and tr.event_id and tr.event_id.event_id == event_id:
                        AlreadyPresentIn.append(participant)
                        break
                user_registration.transactionIds = user_registration.transactionIds + EMAIL_SEPARATOR + transactionId
                AllUsers.append(user_registration)
            else:
                user_reg = UserRegistrations(
                    user=None, email=participant,
                    transactionIds=transactionId
                )
                AllUsers.append(user_reg)

        if len(AlreadyPresentIn) != 0:
            return f"Some/All Participants have already been registered for this event. Those emails are: {AlreadyPresentIn}",AlreadyPresentIn

        tableObject.save()
        for reg in AllUsers:
            reg.save()

        return "",[]


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def apply_event_paid(request: Request):
    try:
        data = request.data
        if not data or not isinstance(data,(dict,QueryDict)):
            return r500("Invalid form")

        try:
            part = data.get('participants',None) # type:ignore
            event_id = data.get('eventId',None) 
            transactionId = data.get('transactionID',None) 
            CAcode = data.get('CACode',None) 
            coupon = data.get('coupon',None) 
            if event_id is None or not isinstance(event_id, str):
                return r500("null event Id , key is eventId")
            elif transactionId is None or not isinstance(transactionId, str):
                return r500("null transaction Id , key is transactionID")
            elif CAcode is None or not isinstance(CAcode, str):
                return r500("null CAcode , key is CACode")
            elif coupon is None or not isinstance(coupon, str):
                return r500("null coupon , key is coupon")
            elif part is None or not isinstance(part,list):
                return r500("null participants , key is participants")
            if any(not isinstance(p, str) for p in part):
                return r500("Following Email is invalid")
            participants :list[str] = [p.strip() for p in part]
            event_id = event_id.strip()
            transactionId = transactionId.strip()
            CAcode = CAcode.strip()
            coupon = coupon.strip()

        except KeyError as e:
            send_error_mail(inspect.stack()[0][3], request.data, e) 
            return r500("Missing required fields: participants, eventId, and transactionId")
        
        try:
            event = Event.objects.get(event_id = event_id)
        except Event.DoesNotExist:
            return r500("No event exists with given event_id")
        
        if event.event_id in CLOSED_REGISTRATIONS:
            return r500(f"Registrations for the event: {event.name} is closed.")

        user = request.user
        if isinstance(user,AnonymousUser) or not user.is_authenticated:
            return r500("Authentication required")
        
        if has_duplicate([p.lower() for p in participants] + [user.email.strip().lower()]):
            return r500("Duplicate emails provided in participants")
        
        # Check if participants' emails are from IIT Palakkad
        verified=False
        if all(is_iitpkd_email(e) for e in participants + [user.email]): 
            verified=True
            transactionId=f"IIT Palakkad Student+{time.time()}{event_id}{user.id}"
        elif not re.fullmatch(r"\d{12}", transactionId):
            return r500("Transaction ID must contain exactly 12 digits")
        
        if event.fee == 0:
            return r500("This event is free. Please use api/event/free/")
                
        # Total participants including the authenticated user
        total_participants = len(participants) + 1

        if not (event.minMember <= total_participants <= event.maxMember):
            return r500(f"Number of participants must be - Min Paticipants: {event.minMember}, max Participants: {event.maxMember} ")

        # Fees Calculation
        if not event.isTeam:
            total_fee = event.fee * total_participants  
        else:
            total_fee = event.fee
        
        # verify coupon
        if coupon != "" and coupon != "null":
            if coupon not in settings.COUPON_CODES:
                return r500(f"Invalid coupon code: {coupon}")
        
            total_fee = 0.9 * total_fee
            total_fee = round(total_fee)

        if coupon == "":
            coupon = "null"
        
        ca_profile = None
        try:
            if CAcode != "null" and CAcode != "":
                ca_profile = CAProfile.objects.get(CACode = CAcode)
                try:
                    if user.caprofile is not None and user.caprofile.CACode == CAcode:
                        return r500("You cannot use your own CA code")
                except CAProfile.DoesNotExist:
                    pass
        except CAProfile.DoesNotExist:
            return ResponseWithCode({"success":False},"CA user not found",439)

        with transaction.atomic():
            if TransactionTable.objects.select_for_update().filter(transaction_id=transactionId).exists():
                return r500("Duplicate transaction ID used for another event")

            eventpaidTableObject = TransactionTable(
                event_id=event,
                user_id = user,
                participants= TransactionTable.serialise_emails(participants),
                transaction_id=transactionId,
                verified=verified,
                CACode=ca_profile,
                total_fee = total_fee,
                coupon = coupon,
                archived = False
            )

            message,regUsers = updateUserRegTable(eventpaidTableObject,participants + [user.email], transactionId,event_id)
            if len(regUsers) != 0:
                transaction.set_rollback(True)
                return ResponseWithCode({
                    "success":False,
                    "registered_users": regUsers
                },message,500)

        if not send_event_registration_mail(participants + [user.email],event.name,verified):
            send_error_mail(inspect.stack()[0][3], request.data, f"Mail not sent while registering for paid event.") 
            return ResponseWithCode({
                "success":False
            },"Event applied successfully. We will verify the transaction in some time. You can check the status in your profile.")

        return ResponseWithCode({
            "success":True
        },"Event applied successfully")
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return r500("Unexpected error occurred")

    

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def apply_event_free(request: Request):
    data = request.data
    if not isinstance(data,(dict,QueryDict)):
        return r500("Data not sent")

    try:
        part = data.get('participants',None)   #type:ignore
        event_id = data.get('eventId',None) 
        if event_id is None or not isinstance(event_id, str):
            return r500("null event Id , key is eventId")
        elif part is None or not isinstance(part,list):
            return r500("null participants , key is participants")
        if any(not isinstance(p, str) for p in part):
            return r500("Following Email is invalid")
        participants :list[str] = [p.strip() for p in part]
        event_id = event_id.strip()

    except KeyError as e:
        send_error_mail(inspect.stack()[0][3], request.data, e) 
        return r500("Missing required fields: participants and eventId")

    user = request.user
    if isinstance(user, AnonymousUser) or not user.is_authenticated:
        return r500("Authentication required")
    
    try:

        try:
            event = Event.objects.get(event_id = event_id)
        except Event.DoesNotExist:
            return r500("No event exists with given event_id")
        
        if event.event_id in CLOSED_REGISTRATIONS:
            return r500(f"Registrations for the event: {event.name} is closed.")
        
        if has_duplicate([p.lower() for p in participants] + [user.email.strip().lower()]):
            return r500("Duplicate emails provided in participants")
        
        transaction_id = f"{user.id}{event_id}free{time.time()}"
        
        # Check if participants' emails are from IIT Palakkad
        verified=False
        if all(is_iitpkd_email(e) for e in participants + [user.email]): 
            verified=True

        if event.fee != 0 and not verified:
            return r500("This event has some fee assigned with it. Please use api/event/paid/")

        # Total participants including the authenticated user
        total_participants = len(participants) + 1

        # Check for Participants
        if not (event.minMember <= total_participants <= event.maxMember):
            return r500(f"Number of participants must be - Min Paticipants: {event.minMember}, max Participants: {event.maxMember} ")
            
        with transaction.atomic():
            eventfreeTableObject = TransactionTable(
                event_id=event,
                user_id = user,
                participants=TransactionTable.serialise_emails(participants),
                transaction_id = transaction_id,
                verified=True,
                archived = False
            )

            message,regUsers = updateUserRegTable(eventfreeTableObject,participants + [user.email], transaction_id,event_id)
            if len(regUsers) != 0:
                transaction.set_rollback(True)
                return ResponseWithCode({
                    "success":False,
                    "registered_users": regUsers
                },message,500)

        if not send_event_registration_mail(participants + [user.email],event.name,True):
            send_error_mail(inspect.stack()[0][3], request.data, f"Mail not sent while registering for free event.") 
            return ResponseWithCode({
                "success":False
            },"Event applied successfully. You can check the status in your profile.")

        return ResponseWithCode({
            "success":True
        },"Event applied successfully")

    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e) 
        return r500("Something went wrong")

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def deregister_event(request: Request):
    data = request.data
    if not isinstance(data,(dict,QueryDict)):
        return r500("Data not sent")

    try:
        event_id = data.get('eventId',None) 
        if event_id is None:
            return r500("null event Id , key is eventId")

        event_id = event_id.strip()

    except KeyError as e:
        send_error_mail(inspect.stack()[0][3], request.data, e) 
        return error_response("Missing required fields: participants and eventId")

    user = request.user
    
    try:

        try:
            event = Event.objects.get(event_id = event_id)
        except Event.DoesNotExist:
            return r500("No event exists with given event_id")
        
        if not hasattr(user, 'userregistrations'):
            return r500("Not registered to the event")
        
        user_registration = user.userregistrations # type:ignore
        trIds=TransactionTable.deserialize_emails(user_registration.transactionIds)
        event_transaction = None

        for trId in trIds:
            transaction = TransactionTable.objects.filter(transaction_id = trId, archived = False).only("user_id", "verified", "event_id", "transaction_id").first()
            if (
                transaction is not None
                and transaction.event_id_id == event_id
            ):
                event_transaction = transaction

        if event_transaction is None:
            return r500("Not registered to the event")
        
        event_user = event_transaction.user_id

        if event_user is None:
            send_error_mail(inspect.stack()[0][3], request.data, f"Unable to find who registered for this event: tr: {event_transaction.transaction_id}") 
            return r500("Unable to find who registered for this event. Please contact the team.")
        
        if event_transaction.verified and "free" not in event_transaction.transaction_id and "IIT Palakkad Student+" not in event_transaction.transaction_id:
            return r500("Your transaction have been verified. Cannot de-register from verified event registrations.")

        if (event_user.username != user.username):
            return r500(f"This event have been registered by {event_user.username}. Please use that account to de-register from the event.")
        
        event_transaction.delete()

        return ResponseWithCode({
            "success":True
        },"Event applied successfully")

    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e) 
        print(e)
        return error_response(f"Something went wrong: {str(e)}")



@api_view(['POST'])
@permission_classes([AllowAny])
def send_grievance(request: Request):
    try:
        data = request.data
        if not isinstance(data,(dict,QueryDict)):
            return r500("Data not sent")
        
        if data.__contains__('name') and data.__contains__('email') and data.__contains__('content'): 
            name = data.get('name',"") # type:ignore
            email = data.get('email',"") # type:ignore
            content = data.get('content',"") # type:ignore
        else:
            return r500("Data not received as required")

        if not isinstance(name, str) or not isinstance(email, str) or not isinstance(content, str):
            return r500("Invalid grievance field types")

        send_mail(
            subject=f"WEBSITE MAIL: Grievance from '{name}'",
            message=f"From {name} ({email}).\n\n{content}",
            from_email=settings.EMAIL_HOST_USER,
            recipient_list=["112501027@smail.iitpkd.ac.in","reehanmathews@gmail.com", "petrichor@iitpkd.ac.in"]
        )
        return ResponseWithCode({
                'success': True
            },"Email sent")

    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e)
        return ResponseWithCode({
                'success': False
            },"Something bad happened",500)

#########################
# CA Profile views

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_ca_user(request:Request):
    if request.method != 'POST':
        return method_not_allowed()
    try:
        user:User = request.user
        if isinstance(user, AnonymousUser) or not user.is_authenticated:
            return r500("Authentication required")
        if not hasattr(user,'caprofile'):
            ca_profile = CAProfile(
                user = user,
                registration = 0  # -1 means not verified
            )
            ca_profile.save()
        else:
            ca_profile = user.caprofile # type:ignore

        return Response({'success': True, 'CACode': ca_profile.CACode})
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e) 
        return r500("Something went wrong")

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def get_ca_user(request:Request):
    if request.method != 'POST':
        return method_not_allowed()
    try:
        user = request.user
        if isinstance(user, AnonymousUser) or not user.is_authenticated:
            return r500("Authentication required")
        if not hasattr(user, 'caprofile'):
            return r500("CAProfile not found")
        ca_profile:CAProfile = user.caprofile

        return Response({'status': 200,"success":True, 
                         'CACode': ca_profile.CACode,
                         "registrations":ca_profile.registration})
    except Exception as e:
        send_error_mail(inspect.stack()[0][3], request.data, e) 
        return r500("Something went wrong")


@api_view(['POST'])
@permission_classes([AllowAny])
def verifyCA(request: Request):
    if request.method != 'POST':
        return method_not_allowed()
    try:
        data = request.data

        if data is None or not isinstance(data,(dict,QueryDict)):
            return r500("Invalid Form")
        

        raw_code = data.get('CACode','')
        if not isinstance(raw_code, str):
            return Response({
                'status': 400,
                'verified': False,
                'message': "Invalid CA code format."
            })
        inputCAcode = raw_code.strip()
        try:
            CAProfile.objects.get(CACode=inputCAcode)

            return Response({
                'status': 200,
                'verified': True,
                'message': "CACode verified."
            })
        except CAProfile.DoesNotExist:
            return Response({
                'status': 404,
                'verified': False,
                'message': "CA code not found in our database."
            })
        except Exception as e:
            send_error_mail(inspect.stack()[0][3], request.data, e)
            return r500("Something bad happened")

    except Exception:
        return Response({
            'status': 400,
            'verified': False,
            'message': "Oops! Unable to complete the request."
        })




@api_view(['POST'])
@permission_classes([IsAdminUser])
def unverifyCA(request: Request):
    try:
        data = request.data

        if data is None or not isinstance(data,(dict,QueryDict)):
            return r500("Invalid Form")
        

        raw_code = data.get('CACode','')
        if not isinstance(raw_code, str):
            return r500("Invalid CA code format")
        inputCAcode = raw_code.strip()

        try:
            ca_profile = CAProfile.objects.get(CACode=inputCAcode)
            user_email = ca_profile.user.email
            profile = Profile.objects.get(user=ca_profile.user)
            username = profile.username
            
            # Delete the profile
            ca_profile.delete()
            
            # Send an email to the user
            subject = "Petrichor Fest - Campus Ambassador Programme Unverification"
            message = f"Hello {username},\n\nYour Campus Ambassador account with CA code {inputCAcode} has not been verified and has been removed from our system."
            from_mail = settings.EMAIL_HOST_USER
            to_mail_ls = [user_email]
            
            send_mail(subject, message, from_mail, to_mail_ls, fail_silently=False)
            
            return Response({
                'status': 200,
                'unverified': True,
                'message': "CA account has been removed and the user has been notified."
            })
        except (CAProfile.DoesNotExist, Profile.DoesNotExist):
            return Response({
                'status': 404,
                'unverified': False,
                'message': "CA code not found in our database."
            })
        except Exception as e:
            send_error_mail(inspect.stack()[0][3], request.data, e)
            return r500("Something bad happened")

    except Exception:
        return Response({
            'status': 400,
            'unverified': False,
            'message': "Oops! Unable to complete the request."
        })
