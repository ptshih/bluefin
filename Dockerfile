FROM node:26-slim

WORKDIR /app
ENV NODE_ENV=production

COPY package.json package-lock.json ./
RUN npm ci --omit=dev && npm cache clean --force

COPY src ./src
COPY data/bluefin.db ./data/bluefin.db

USER node
EXPOSE 8080
CMD ["node", "src/server.mjs"]
