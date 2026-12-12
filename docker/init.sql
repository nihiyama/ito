-- Dedicated non-superuser for the local ito database.
CREATE ROLE ito_app LOGIN PASSWORD 'ito_local';
CREATE DATABASE ito OWNER ito_app;
