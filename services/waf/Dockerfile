FROM golang:1.26-alpine AS build
WORKDIR /src
COPY . .
ENV CGO_ENABLED=0
RUN go mod download && go mod verify && go test ./... && go build -trimpath -o /waf .
FROM scratch
COPY --from=build /waf /waf
USER 10001:10001
ENTRYPOINT ["/waf"]
