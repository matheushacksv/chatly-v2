import logging
from datetime import timedelta
from pathlib import Path

import sentry_sdk
from decouple import Csv, config
from sentry_sdk.integrations.logging import LoggingIntegration

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/6.0/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = config('SECRET_KEY')

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = config('DEBUG', cast=bool)

ALLOWED_HOSTS = config('ALLOWED_HOSTS', cast=Csv())
# nome do serviço na rede do compose: o OpenWA chama o webhook em http://api:8000.
# De fora não chega Host 'api': o Caddy só roteia o domínio público.
if 'api' not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append('api')

CORS_ALLOWED_ORIGINS = config('CORS_ALLOWED_ORIGINS', cast=Csv(), default='http://localhost:3000')

CSRF_TRUSTED_ORIGINS = config('CSRF_TRUSTED_ORIGINS', cast=Csv(), default='')
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.postgres',
    # Ninja
    'ninja',
    # Cors
    'corsheaders',
    # Local apps
    'apps.accounts',
    'apps.companies',
    'apps.agents',
    'apps.chats',
    'apps.crm',
    'apps.personal',
    'apps.automations',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'core.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'core.wsgi.application'


# Database
# https://docs.djangoproject.com/en/6.0/ref/settings/#databases

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': config('POSTGRES_DB'),
        'USER': config('POSTGRES_USER'),
        'PASSWORD': config('POSTGRES_PASSWORD'),
        'HOST': config('POSTGRES_HOST'),
        'PORT': config('POSTGRES_PORT'),
        'CONN_MAX_AGE': 60,
    }
}


# Password validation
# https://docs.djangoproject.com/en/6.0/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

AUTH_USER_MODEL = 'accounts.User'

# Internationalization
# https://docs.djangoproject.com/en/6.0/topics/i18n/

LANGUAGE_CODE = 'pt-BR'

TIME_ZONE = 'America/Sao_Paulo'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.0/howto/static-files/

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
MEDIA_ROOT = 'media/'
MEDIA_URL = 'media/'

# Ninja JWT

NINJA_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=30),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
}

# Email

EMAIL_BACKEND = config('EMAIL_BACKEND', default='django.core.mail.backends.console.EmailBackend')
EMAIL_HOST = config('EMAIL_HOST', default='')
EMAIL_PORT = config('EMAIL_PORT', cast=int, default=587)
EMAIL_USE_TLS = config('EMAIL_USE_TLS', cast=bool, default=True)
EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')

# Redis
REDIS_URL = config('REDIS_URL', default='redis://localhost:6379/0')
# compartilhado entre api e worker (o padrão em memória é por processo)
CACHES = {'default': {'BACKEND': 'django.core.cache.backends.redis.RedisCache', 'LOCATION': REDIS_URL}}

# Storages

# MinIO próprio e privado: nada é público, o navegador recebe URL assinada que expira.
# MINIO_ENDPOINT_URL é o endereço interno (http://minio:9000); MINIO_PUBLIC_URL é onde o navegador
# chega no MinIO (em prod o Caddy encaminha /media/* -> bucket `media`, então o bucket tem que se
# chamar `media`). Ver core/storage.py.
MINIO_PUBLIC_URL = config('MINIO_PUBLIC_URL', default=config('MINIO_ENDPOINT_URL'))

STORAGES = {
    'default': {
        'BACKEND': 'core.storage.PrivateMediaStorage',
        'OPTIONS': {
            'endpoint_url': config('MINIO_ENDPOINT_URL'),
            'access_key': config('MINIO_ACCESS_KEY'),
            'secret_key': config('MINIO_SECRET_KEY'),
            'bucket_name': config('MINIO_BUCKET_NAME'),
            'region_name': 'us-east-1',
            'signature_version': 's3v4',
            'addressing_style': 'path',
            'default_acl': None,
            'querystring_auth': True,
            'querystring_expire': 2 * 60 * 60,
            'file_overwrite': False,
        },
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}

# Fernet
FIELD_ENCRYPTION_KEY = config('FIELD_ENCRYPTION_KEY')

# Celery
CELERY_BROKER_URL = config('CELERY_BROKER_URL', default='redis://localhost:6379/0')
# Redis reentrega task com ETA além disso (o padrão é 1h): a IA fora do horário espera até 7 dias
CELERY_BROKER_TRANSPORT_OPTIONS = {'visibility_timeout': 8 * 24 * 3600}

# Groq (Transcription)
GROQ_API_KEY = config('GROQ_API_KEY')

# Embeddings
EMBEDDING_API_KEY = config('EMBEDDING_API_KEY')

# Frontend
FRONTEND_URL = config('FRONTEND_URL', default='http://localhost:3000')

# OpenWA (WhatsApp pessoal)
OPENWA_API_URL = config('OPENWA_API_URL')
OPENWA_API_KEY = config('OPENWA_API_KEY')
OPENWA_WEBHOOK_SECRET = config('OPENWA_WEBHOOK_SECRET')
# URL que o OpenWA chama; na rede do compose é interna (http://api:8000/api/personal/webhook)
OPENWA_WEBHOOK_URL = config('OPENWA_WEBHOOK_URL')
# sufixo de JID do engine: baileys usa @s.whatsapp.net, whatsapp-web.js usa @c.us
OPENWA_JID_SUFFIX = config('OPENWA_JID_SUFFIX', default='@s.whatsapp.net')

# cobrança por plano; desligada por padrão (servidor do cliente fica de fora), liga só no chatly
BILLING_ENABLED = config('BILLING_ENABLED', default=False, cast=bool)
TRIAL_DAYS = config('TRIAL_DAYS', default=14, cast=int)

# Sentry: o SDK lê SENTRY_DSN, SENTRY_ENVIRONMENT e SENTRY_RELEASE do ambiente; sem DSN não envia nada (dev, testes).
# Django, Celery, Redis e httpx entram sozinhos. Conversa de cliente não sai daqui: nada de corpo de requisição,
# variáveis locais (mensagens, chaves de API), parâmetros de SQL nem prompt/resposta da IA (decisão: só métricas da IA).
SENTRY_AI_TASKS = {
    'apps.chats.tasks.process_incoming_message',
    'apps.chats.tasks.update_contact_memory',
    'apps.crm.tasks.note_ai_conversation',
}


def _traces_sampler(context: dict) -> float:
    # toda execução da IA vira trace (Agent Tracing: custo, tokens, ferramentas); o resto fica em 10%
    return 1.0 if context.get('celery_job', {}).get('task') in SENTRY_AI_TASKS else 0.1


sentry_sdk.init(
    traces_sampler=_traces_sampler,
    # warning em diante vira log no Sentry, logger.error/exception vira issue; info de lib (httpx, celery) fica de fora
    integrations=[LoggingIntegration(level=logging.WARNING, event_level=logging.ERROR)],
    data_collection={
        'user_info': False,
        'http_bodies': [],
        'stack_frame_variables': False,
        'database_query_data': False,
        'queues': False,
        'gen_ai': {'inputs': False, 'outputs': False},
    },
)
