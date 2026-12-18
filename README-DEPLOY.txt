Reel of Life storefront — deploy bundle, prepared 2026-12-17 (for Friday night 2026-12-18 domain move)
USE THIS BUNDLE. Do NOT use reeloflife-storefront-deploy-2026-12-16.zip — it predates the
2026-12-17 playback fixes and carries the heavier film encodes.

Contents: index.html + assets/ exported from the current private storefront artifact
(reel-of-life-storefront, live version v17 on 2026-12-17), with inlined assets restored
to separate files so films/songs stream as real files. Design, wording, Coming Soon
prominence, Sound Lab, and film choices unchanged.
Classic button plays Classic v6 (480p light encode,
assets/reel-of-life-classic-90-second-film-v6-480p-2026-12-17.mp4, 5,169,844 bytes).
Living Memory button plays Living Memory v9 (480p light encode,
assets/reel-of-life-90-second-film-v9-480p-2026-12-17.mp4, 5,745,004 bytes).
Classic = v6 PENDING Ken's verdict. Do NOT swap in Classic v7-v10 or the Niagara 2.5D
proof (v3 awaiting Ken's verdict) unless Ken approves a swap.
Sound Lab: 17 songs behind the top tab. Create My Film opens the two-choice dialog
("How would you like your film made?"). COMING SOON prominent. No prices, no checkout,
no ordering, no uploads — nothing operational.

To deploy on DigitalOcean App Platform (static site): point the app at this site/ folder,
test on the temporary *.ondigitalocean.app address first (phone + laptop, both films with
sound), then add reeloflife.com + www.
DNS (Namecheap): KEEP Namecheap nameservers (BasicDNS). Change ONLY the website records
(apex A / www CNAME) exactly as DigitalOcean's custom-domain screen instructs.
Do NOT touch nameservers, MX, or SPF TXT — email forwarding (MX eforward1-5,
SPF include:spf.efwd.registrar-servers.com) must be preserved.
Rollback: apex A 172.66.3.26 / 162.159.143.30, www CNAME custom-domains.chatgpt.site.
