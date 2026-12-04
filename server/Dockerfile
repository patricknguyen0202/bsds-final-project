# Game server image. Build context is this directory (server/):
#   docker build --platform linux/amd64 -t quiz-server server
# The EC2 instances are x86, so build for linux/amd64 (an arm64 Mac needs the flag).

FROM golang:1.24-alpine AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /gameserver ./cmd/gameserver

FROM alpine:3.20
# CA certificates: the DynamoDB client talks to AWS over HTTPS.
RUN apk add --no-cache ca-certificates
COPY --from=build /gameserver /gameserver
EXPOSE 8080
ENTRYPOINT ["/gameserver"]
