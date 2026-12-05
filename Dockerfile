FROM alpine:latest

# SSH relay for ios-mcp: the phone (jailbroken iPhone, ios-mcp on :8090)
# connects OUTBOUND with `ssh -R 18090:localhost:8090`, and Torque
# connects with `ssh -L 18090:localhost:18090`. One public port only.
RUN apk add --no-cache openssh-server && \
    mkdir -p /run/sshd /etc/ssh && \
    adduser -D -s /bin/sh relay && \
    mkdir -p /home/relay/.ssh && \
    chmod 700 /home/relay/.ssh && \
    chown -R relay:relay /home/relay/.ssh

COPY sshd_config /etc/ssh/sshd_config
COPY authorized_keys /home/relay/.ssh/authorized_keys
COPY entrypoint.sh /entrypoint.sh
RUN chmod 600 /home/relay/.ssh/authorized_keys && \
    chown relay:relay /home/relay/.ssh/authorized_keys && \
    chmod +x /entrypoint.sh

EXPOSE 2222
CMD ["/entrypoint.sh"]
