# PostgreSQL

- **Host:** LXC 201, `postgresql`, 192.0.2.20, Debian 13
- **Version:** PostgreSQL 18

## Network access

`listen_addresses = '*'` on port 5432. Clients connect straight to the container:

```bash
psql -h 192.0.2.20 -U git -d gitdb
```

## pg_hba.conf

Every real consumer has a narrow rule. The file lives at
`/etc/postgresql/18/main/pg_hba.conf`; reload with
`systemctl reload postgresql@18-main`, no restart.

> **⚠️ The LAN catch-all admits any role to any database.** Add a reject line
> for a role that must not reach the others.
