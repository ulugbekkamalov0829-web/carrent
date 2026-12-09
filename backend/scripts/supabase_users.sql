-- CarRent: foydalanuvchilar ro'yxatini Supabase panelida ko'rish uchun jadval.
-- Supabase > SQL Editor > New query > shuni qo'yib Run bosing (bir marta).
-- Parol hash'i bu jadvalda YO'Q. Server service_role kaliti bilan yozadi (RLS uni chetlab o'tadi).

create table if not exists public.users_view (
    id             bigint primary key,
    full_name      text,
    email          text,
    phone          text,
    phone_norm     text,
    region         text,
    district       text,
    role           text,
    active_mode    text,
    lang           text,
    is_active      boolean,
    email_verified boolean,
    phone_verified boolean,
    created_at     timestamptz,
    deleted_at     timestamptz
);

-- RLS yoqiladi va hech qanday siyosat berilmaydi: anon/authenticated kalitlar bu jadvalni O'QIY OLMAYDI.
-- Table Editor (siz) va server (service_role) kira oladi.
alter table public.users_view enable row level security;
