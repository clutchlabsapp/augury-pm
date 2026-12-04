# Augury, a route editor for Pomerium

A small web page for adding, editing, reordering and deleting the `routes:`
in a Pomerium Core `config.yaml`. Nothing else in the file is touched. Be sure
to set up authentication in Pomerium before trying to use Augury.

![Screenshot of Augury](screenshot.webp)

## Setup

1. Create an initial `config.yaml` for Pomerium inside a folder called `pomerium/` with authentication settings.
2. Use the included `docker-compose.yml` (or copy the `augury-pm` service
   into yours).
3. Add a route for the editor itself to `config.yaml` by hand, limited to
   admins, for example:

   ```yaml
   routes:
     - name: augury-pm
       from: https://routes.example.com
       to: http://augury-pm:8080
       prefix: /augury-pm
       preserve_host_header: true
       policy:
         allow:
           or:
             - email:
                 is: you@example.com
   ```

4. `docker compose up -d`, then open https://routes.example.com/augury-pm.

## Important

- **Share the folder, not the single file.** Both containers must mount the
  folder that holds `config.yaml`. The editor saves by writing a new file and
  swapping it in, which doesn't work when only the single file is shared.
- **Don't give the editor a public port.** Anyone who can reach it can change
  your routes. Keep it reachable only through Pomerium with an admin-only policy.
- If you break or delete the editor's own route, fix it by hand in `config.yaml`.
- Pomerium picks up changes to its config file on its own. If a change doesn't
  take effect, restart the Pomerium container.

## Behavior

- Each save keeps a copy of the previous file in `pomerium/backups/`
  (last 20, change with `KEEP_BACKUPS`).
- If the file was changed by someone else (or by hand) after you opened the
  page, the save is refused so nothing is overwritten.
- Comments inside the routes you edit may be lost; comments elsewhere in the
  file are kept.
