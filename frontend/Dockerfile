FROM node:22-alpine AS build
WORKDIR /srv/frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
COPY backend/tests/fixtures/review_example.json /srv/backend/tests/fixtures/review_example.json
RUN npm run build
FROM nginxinc/nginx-unprivileged:stable-alpine
COPY frontend/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /srv/frontend/dist /usr/share/nginx/html
EXPOSE 8080
