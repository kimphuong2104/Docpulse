#!/bin/sh
node /app/server.js &
exec nginx -c /etc/nginx/nginx.conf -g "daemon off;"
