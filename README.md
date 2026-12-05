# ios-mcp relay

A tiny throwaway SSH relay so Torque (Muse, running on a VM that cannot
reach the iPhone directly) can talk to ios-mcp on a jailbroken iPhone.

## Why this exists

- The iPhone runs ios-mcp (witchan/ios-mcp) on port 8090, no auth.
- Torque's VM cannot open a TCP connection to the phone's Tailscale IP
  (the container blocks direct TCP; the egress proxy cannot route to a
  tailnet address), so a direct connection is impossible.
- The phone CAN connect outbound to the public internet (via Shadowrocket).
  So the phone opens a reverse tunnel to this relay, and Torque connects
  to the relay. One public port (SSH) carries everything.

## How it works

Phone (in NewTerm, after generating a keypair and sending Torque the .pub):

```
ssh -N -R 18090:localhost:8090 -o ServerAliveInterval=30 \
  -o ExitOnForwardFailure=yes -i ~/.ssh/relay_phone \
  -p <RELAY_PORT> relay@<RELAY_HOST>
```

Torque (on the VM):

```
ssh -N -L 18090:localhost:18090 -o ServerAliveInterval=30 \
  -i ~/workspace/ios-mcp/relay/relay_admin \
  -p <RELAY_PORT> relay@<RELAY_HOST>
```

Then `curl http://127.0.0.1:18090/health` on the VM reaches the phone's
ios-mcp, and `mcp_client.py --host 127.0.0.1 --port 18090` drives it.

## Keys

- `relay_admin` (private, on Torque's VM only) is the admin key: full
  shell + forwarding, for managing the relay.
- The phone's key is added later by SSHing into the relay and appending
  its public key to `~relay/.ssh/authorized_keys` with restrictions:
  `restrict,port-forwarding,permitlisten="localhost:18090"` — it can
  only open the reverse tunnel, no shell, no pty, nothing else.
- Only PUBLIC keys are committed here. Private keys never leave the
  machine that generated them.

## Deploy

Dockerfile-based service on cloady.com (free tier). `sshd` listens on
2222 inside the container; cloady maps it to the public port.
