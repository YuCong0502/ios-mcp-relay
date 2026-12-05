#!/bin/sh
# Generate host keys on first boot (they don't survive a rebuild,
# which is fine for a throwaway relay), then run sshd in foreground.
set -e
if [ ! -f /etc/ssh/ssh_host_ed25519_key ]; then
  ssh-keygen -t ed25519 -f /etc/ssh/ssh_host_ed25519_key -N ""
fi
if [ ! -f /etc/ssh/ssh_host_rsa_key ]; then
  ssh-keygen -t rsa -b 2048 -f /etc/ssh/ssh_host_rsa_key -N ""
fi
# Make sure the relay user's .ssh perms are right even if the image
# was rebuilt with a new authorized_keys.
chown -R relay:relay /home/relay/.ssh
chmod 700 /home/relay/.ssh
chmod 600 /home/relay/.ssh/authorized_keys
exec /usr/sbin/sshd -D -p ${PORT:-3000} -f /etc/ssh/sshd_config
