# Vendored front-end files

No Node toolchain (decision D1): HTMX is served as plain files from here.

| File | Package | Version | Source | sha256 |
|------|---------|---------|--------|--------|
| `htmx-2.0.11.min.js` | `htmx.org` | 2.0.11 | `https://registry.npmjs.org/htmx.org/-/htmx.org-2.0.11.tgz`, `package/dist/htmx.min.js` | `d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717` |
| `htmx-ext-sse-2.2.4.min.js` | `htmx-ext-sse` | 2.2.4 | `https://registry.npmjs.org/htmx-ext-sse/-/htmx-ext-sse-2.2.4.tgz`, `package/dist/sse.min.js` | `98a46496de0c3605fbffdce9167ba427bdd9553184f83f149c261891a92c0136` |

Both tarballs were checked against the npm registry's published `sha512` integrity values
before extraction. Licenses: `HTMX-LICENSE` (0BSD) and `HTMX-EXT-SSE-LICENSE` (0BSD). To upgrade: download the
new tarball, verify its integrity value, replace the file, update this table and the
`<script>` tags in `templates/base.html`.
