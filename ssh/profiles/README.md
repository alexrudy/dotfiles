# SSH profiles

Each file here is a piece of SSH config that a machine can opt in to. Nothing
in this folder is active until you link it into `~/.ssh/conf.d`, which
`~/.ssh/config` includes. Git ignores `conf.d`, so each machine keeps its own
choices.

## Turn a profile on

```sh
ln -s ../../profiles/50-linode.config ~/.ssh/conf.d/
ln -s ../../profiles/51-linode-pq.config ~/.ssh/conf.d/   # or 51-linode-1password
```

The relative path works because `~/.ssh` is a link to `ssh/ssh.dir` in this
repo. To turn a profile off, delete the link. Once linked, a profile picks up
edits whenever the dotfiles update.

| Profile | What it does | Needs |
|---|---|---|
| `50-linode.config` | Linode aliases, shared server settings and Lish | `~/.ssh/id_linode_ed25519.pub` and 1Password, for Lish |
| `51-linode-pq.config` | Post-quantum key on disk for the servers | A key on this machine (below) |
| `51-linode-1password.config` | 1Password's Ed25519 key for the servers | `~/.ssh/id_linode_ed25519.pub` |
| `80-multiplex.config` | Shares one connection per host | Nothing |
| `90-1password.config` | 1Password agent for all other hosts | 1Password's SSH agent, at `~/.1password/agent.sock` |

## Work settings and other private config

This repo is public. Put private settings in a regular file in `~/.ssh/conf.d`,
such as `40-work.config`, instead of here. SSH reads it like any other profile,
but it exists only on that machine, so back it up some other way.

## Order matters

SSH reads these files in alphabetical order and uses the first value it finds
for most settings. Specific hosts get low numbers and catch-all defaults get
high ones.

## Linode post-quantum key

Only needed for `51-linode-pq.config`. Link one `51-linode-*` profile, not both.

Make a separate key on each machine, with the same filename, so that one
machine can be revoked without affecting the others:

```sh
ssh-keygen -t mldsa44-ed25519 -f ~/.ssh/id_linode_mldsa44_ed25519 -C "linode-$(hostname -s)"
```

Then add the `.pub` file to `~/.ssh/authorized_keys` on each server. Both ends
need OpenSSH 10.6 or later. On Debian 13, that comes from backports.
