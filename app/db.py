from supabase import create_client, Client
from app.config import settings

# Backend-এ admin ও server-side কাজের জন্য service role client
supabase_admin: Client = create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY)
# Auth-এর জন্য public client
supabase_auth: Client = create_client(settings.SUPABASE_URL, settings.SUPABASE_ANON_KEY)
