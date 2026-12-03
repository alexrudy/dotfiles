# proxy

Give apps names: `board.localhost` for a port on this machine, `wiki.localhost` for a
port on another host reached over ssh.

    proxy setup                 # once: caddy, launchd
    proxy add board 5000        # http://board.localhost -> 127.0.0.1:5000
    proxy add wiki devbox:3000  # http://wiki.localhost  -> ssh -L to devbox:3000
    proxy ls
    proxy rm wiki

## How it works

    browser -> board.localhost -> the OS (*.localhost -> loopback)
                          -> Caddy on :80, routes by Host
                               board.localhost -> 127.0.0.1:5000
                               wiki.localhost  -> 127.0.0.1:20000 == ssh -L ==> devbox:3000

- `add`/`rm` only edit `~/.config/proxy/apps.toml`.
- `proxy daemon` (a launchd agent, log in `/tmp/com.alexrudy.proxy.log`)
  watches that file, regenerates the Caddyfile, hot-reloads Caddy, and
  starts/stops one `ssh -N -L` per remote app, restarting it with backoff.
- Remote apps get a stable local port from 20000-20999, stored in apps.toml.
- Tunnels use your normal `~/.ssh/config` (ProxyJump, ControlMaster, ...) and
  `BatchMode`, so the host must be reachable without a prompt.
- Caddy listens on :80 (macOS only lets unprivileged processes bind the
  wildcard address there) and aborts any non-loopback client. Plain HTTP.
- Servers that check the `Host` header (Vite, Django) need
  `proxy add ... --rewrite-host`.

## Domain

`*.localhost` needs no DNS setup. Another domain (`domain = "test"` in
apps.toml) makes `proxy setup` configure dnsmasq and print the sudo steps for
`/etc/resolver`. On one work machine `.test` never resolved even though dnsmasq
answered correctly, which is why `.localhost` is the default.
