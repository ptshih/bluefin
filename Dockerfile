FROM node:24-slim

WORKDIR /app
ENV NODE_ENV=production

COPY package.json package-lock.json ./
RUN npm ci --omit=dev && npm cache clean --force

COPY src ./src
COPY data/layers ./data/layers

USER node
EXPOSE 8080
CMD ["node", "src/server.mjs"]
