# Unlisted product-tour share link

`docs/product-tour/` is an internal/prospect-facing tour of both brands. It is
served by `construction_main.py` behind a token, not by the public site.

## Configuration

Set one environment variable in the app's env file (production:
`/opt/bizstack/construction.env`):

```bash
TOUR_SHARE_TOKEN=<a long random token>
```

Generate one with:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

The token is compared with `secrets.compare_digest`. **If the variable is unset
or empty, the route returns 404** — there is no default token in the code.

## Routes

| Route | Purpose |
|---|---|
| `GET /tour/{token}` | Renders `docs/product-tour/README.md` as HTML |
| `GET /tour/{token}/images/{filename}` | Serves a `.jpg` from `docs/product-tour/images/` |

The share URL is:

```
https://construction.bizstackperks.com/tour/<token>
```

## Privacy

- The page sends `X-Robots-Tag: noindex, nofollow` and carries the same meta
  robots tag.
- `robots.txt` disallows `/tour/`.
- Nothing links to it from the navbar, footer, sitemap or any template.
- Image filenames are resolved with `Path.resolve()` and must be a direct child
  of `docs/product-tour/images/`; traversal, absolute paths and non-`.jpg`
  files return 404.
- Rotating `TOUR_SHARE_TOKEN` invalidates the old link immediately; no rebuild is
  needed, only a container restart.

## Tests

`test_tour_share.py` covers the valid render, unset/wrong token 404s, image
serving, traversal blocking, the noindex headers and the absence of any
template link to `/tour/`.
