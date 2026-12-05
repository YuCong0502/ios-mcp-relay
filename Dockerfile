FROM alpine:latest

# ios-mcp HTTP relay (replaces the SSH relay: the phone's proxy blocks
# raw SSH/TCP, but HTTPS to Cloady:443 works, and Cloady forwards it
# here as plain HTTP on the container port 3000).
RUN apk add --no-cache python3

COPY relay_server.py /relay_server.py

EXPOSE 3000
CMD ["python3", "/relay_server.py"]
