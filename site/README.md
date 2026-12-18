# VMBridge site

Static pages for VMBridge for Parallels Desktop. The origin is configurable.
The default public origin is:

https://vmbridge.app

Cloudflare Pages project `vmbridge` is the alternative:

https://vmbridge.pages.dev

Build with the origin you are publishing:

```bash
python site/build_site.py --out site/out
VMBRIDGE_SITE_URL=https://vmbridge.pages.dev python site/build_site.py --out site/out
```

`site/out` is what you publish. Canonical URLs, the sitemap, Open Graph tags,
the Sparkle appcast, and `llms.txt` all use that origin. The build writes the
custom domain to `CNAME` and writes `.nojekyll`.

## GitHub Pages

The public site is https://vmbridge.app. The Pages repository is
`vmbridgeapp/vmbridgeapp.github.io`. Pages deploys the default branch, folder `/`.

`scripts/publish-site.sh` rebuilds `site/out` for that origin and pushes the
files to the repository root. It also copies `site/build_site.py`, which the
Pages repository rebuilds from on later commits under `site/`. The script
needs `VMBRIDGE_PAGES_TOKEN` with contents write on that repository. Without
the token it stops and names the missing access.

The **Site** workflow (`workflow_dispatch`) always uploads a `vmbridge-site`
artifact. When `site_url` is `https://vmbridge.app` and the secret
`VMBRIDGE_PAGES_TOKEN` is set, the workflow downloads the versioned DMG and signed `appcast.xml` from the matching
GitHub release tag (for example, `v1.1.0`) and runs `scripts/publish-site.sh`.
Attach the signed appcast to the release before publishing.

## Cloudflare Pages

1. Create a Pages project named `vmbridge`. The default hostname is https://vmbridge.pages.dev.
2. Build with `VMBRIDGE_SITE_URL=https://vmbridge.pages.dev`.
3. Set the project output directory to `site/out`.
4. Use the alternative hostname only for an intentional Cloudflare deployment.

## Sparkle

`site/out/appcast.xml` is generated from `macos/Sparkle/appcast-template.xml`
with the same base URL. The enclosure URL is `{origin}/vmbridge-{version}.dmg`.
Replace `ED_SIGNATURE` with the signature from Sparkle's `sign_update` before
pointing the app at the feed. If `SPARKLE_FEED_URL` is unset, the macOS build
uses `$VMBRIDGE_SITE_URL/appcast.xml`, or `https://vmbridge.app/appcast.xml`
when the site URL is also unset.

## Google Search Console

1. Add a property for the origin you actually publish (`https://vmbridge.app` or `https://vmbridge.pages.dev`). Use the URL-prefix property that matches `VMBRIDGE_SITE_URL`.
2. Choose the HTML tag method. Search Console shows a meta tag whose content is a token.
3. Rebuild with that token:

```bash
VMBRIDGE_GSC_VERIFICATION='the-token-from-search-console' python site/build_site.py --out site/out
```

4. Publish `site/out` again and click Verify.

Until you set the variable, every page includes:

```html
<meta name="google-site-verification" content="REPLACE_WITH_GOOGLE_SEARCH_CONSOLE_TOKEN">
```

That placeholder does not verify. Replace it before you expect Search Console to pass.

After verification, submit `sitemap.xml` (for example `https://vmbridge.app/sitemap.xml`).

## What the build writes

- Unique `<title>` and meta description on each page
- `link rel=canonical` from the base URL
- Open Graph and Twitter large-image tags (`assets/og.png`, 1200×630)
- JSON-LD: `SoftwareApplication` with MIT metadata on the home page, `FAQPage` on `/faq/`, `Organization`, and `BreadcrumbList`
- `sitemap.xml`, `robots.txt` (GPTBot, ClaudeBot, PerplexityBot, and Google-Extended are allowed)
- `/llms.txt` and `/llms-full.txt`
- Docs as HTML and as plain Markdown, including `/docs/quickstart/`
- Keyword pages, a factual comparison page, a privacy policy, and a trademark notice
- A light theme, a dark theme that follows the system, and a Theme button that stores the choice in `localStorage`
- Download the versioned DMG from this site or [view the source on GitHub](https://github.com/AlexmChadwick/vmbridge).
