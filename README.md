# Predicted Stocks Week 01 — probe-only overnight SPY/QQQ

Entry make.fun: https://make.fun/bounty/predicted-stocks-week-01

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/Aniichan/kiwkiw-stocks-professional/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/Aniichan/kiwkiw-stocks-professional/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

Bot paper saham predicted.gg, agent `kiwkiw-stocks-professional`
(`agt_imgb6yestnsxkssw2ozvdlh2mq`, equity venue $100.000, seq1 = order
bind BTC-USD resting @ $1 belum fill, nol order race).

## Keputusan probe (jujur: backtest GAGAL gate)

Strategi awal *vol-targeted overnight drift* SPY+QQQ **gagal gate backtest:
DSR 0,858 < 0,90**. Vonis operator 2026-12-24: **probe minimum + sisa cash**,
bukan sizing penuh. Sizing "full" lama (s.d. $24.000/simbol di equity $100k)
sudah **dihapus dari kode** dan dikunci probe-only keras:

- Entry maksimum **$100/simbol** apa pun vol/rem/config/env
  (`ENTRY_USD_HARD_CAP` di `bot/config.py`). Menaikkan cap = edit konstanta
  + review ulang; tidak ada env/config yang bisa membukanya.
- Berlapis: `Config.validate` menolak `BOT_PROBE_USD > 100` (termasuk
  NaN/inf/overflow `1e309`), `strategy.plan_entry` hanya probe (probe tidak
  aktif eksplisit = flat, rem ≥3bp atau NaN = flat, nilai jahat hasil mutasi
  sesudah validate di-clamp/ditolak), `client.build_payload`/`assert_payload`
  menolak buy notional >$100 dan buy qty (selundupan nilai tanpa harga;
  sell wajib qty holding penuh), engine mengecek ulang plan + pending
  sebelum kirim (pending tamper $24k = nol kirim + halt). Env sizing selain
  `BOT_PROBE_USD` sengaja tidak dibaca.
- Jadwal sinyal tetap: beli 5 menit sebelum close NYSE (buffer berhenti
  30 dtk sebelum close), jual 09:35 ET sesi berikutnya, flat intraday.
  Sesi 24 Des 2026 early close 13:00 ET = 01:00 WIB 25 Des; jendela entry
  probe **00:55–00:59:30 WIB**, exit 28 Des 09:35 ET = 21:35 WIB.
  Pace: 3 overnight tersisa (24→28, 28→29, 29→30 Des) × 2 simbol × 2 sisi
  = 12 fills, gate ≥10; pace alarm bila gate tak lagi terkejar.

## Feed live gratis tanpa key (Yahoo chart last-price)

Venue tidak menyediakan quote. Sumber publik diuji nyata dari VM operator
2026-12-24 14:50 WIB (market tutup): Stooq = halaman JS-verify/404
(diblokir), Nasdaq `api.nasdaq.com` = timeout 15 dtk ×2, Yahoo v7 quote =
Unauthorized (butuh crumb), **Yahoo v8 chart jalan tanpa key**
(`query1.finance.yahoo.com/v8/finance/chart/<SYM>?interval=1m&range=1d`,
meta `regularMarketPrice` + `regularMarketTime`). Fetch nyata read-only
14:53 WIB: SPY last 734,44, QQQ last 677,26, timestamp 23 Des 21:00 UTC
(close sesi lalu), age 39.190 dtk → gate stale menolak dengan benar
(exit 3), latency fetch 0,96/0,92 dtk.

Batas jujur: ini **last price, bukan bid/ask** — spread/depth tidak terukur
dari sumber ini dan tidak dikarang (`Quote.kind="last"`; gate freshness +
sanity harga fail-closed: stale > cap, timestamp masa depan, simbol/currency
beda, harga non-finite/aneh, deviasi >10% dari previousClose, JSON rusak,
satu simbol gagal = semua blocked). Endpoint Yahoo tidak resmi dan tidak
terdokumentasi publik; lisensi/ToS Yahoo tidak memberi hak redistribusi
atau jaminan SLA — dipakai read-only volume rendah (1 fetch/simbol/tick)
untuk probe paper, bukan produk data. **Delay saat sesi BELUM terukur** —
wajib ukur di open sesi sebelum entry: `python3 run_bot.py --feed-check`
(read-only, nol order, cetak last/age/latency). Age gate default runner
300 dtk untuk feed Yahoo (`BOT_MAX_QUOTE_AGE_S` bisa mengubah, pagar keras
1200 dtk); bila age terukur saat sesi > cap, entry terblokir jujur sampai
operator memutuskan sadar. Alpaca IEX/Tiingo tetap interface injeksi
(butuh key Secure Vault, belum ada).

Keselamatan lain: pending journal dicek sebelum plan baru (tick berulang
tidak membuat order/n baru; ambiguous di-resend payload+id
`mf1.<commit8>.<n>` sama; exception transport tak dikenal tidak membuang
pending), binding keras commit8 = HEAD repo + handle persis + state
ter-stamp (mismatch FATAL), exit terlewat/forced-exit sesi terakhir (sell
kapan pun holding & market buka, tanpa quote gate), kill-loss
kumulatif/overnight memblokir entry saja (exit tetap boleh),
unhalt/drop-pending hanya confirm operator persis, NaN/inf ditolak di
quote/vol/payload, state validate penuh + tombstone corrupt unik,
dry-run default, nol API key di env/file (key hanya Secure Vault helper
`custom.predicted-gg-stocks`; instruments stock + window class stock
diparameterkan di salinan lokal `bot/venue.py`, connector tidak diedit).

Fix QC musuh ronde2 (sebelum order pertama): H1 quote satu simbol hilang
dari dict feed = fail-closed nol entry (bukan continue); H2 pending entry
expiry lewat close sesi asal, tidak di-resend sesi berikut (pending sell
tetap dikejar); H3 exit tidak dimatikan equity NaN/0, posisi asing
(entry saja yang diblokir, sell SPY/QQQ tetap jalan), atau ack bentuk
tak dikenal — ack terbungkus `{"order": {...}}` dikenali; H4 runner loop
tahan gagal fetch/tick, `now` diambil sesudah fetch dan jam segar dicek
ulang sebelum kirim (entry hanya di jendela entry sesi yang sama);
H5 lock seumur proses runner + state di-reload di dalam lock tiap
tick/reconcile/operator op (unhalt/drop-pending ikut lock, stop runner
dulu); H6 account `agent_id` wajib persis `agt_imgb6yestnsxkssw2ozvdlh2mq`
sebelum order pertama, mismatch/hilang = halt nol order; M1 408/429
tidak mem-pop pending; M2 `client_order_id` raksasa tidak crash seeding;
M3 qty bool ditolak di posisi/payload/filled.

Fix QC musuh ronde3 (state-tamper): duplikat pending per simbol ditolak
(maks 1 pending/simbol, anti entry $100+$100=$200/simbol; kind wajib cocok
side, cid tag commit state, n < next_order_n); pending sell qty raksasa
ditolak cap keras 10 saham (`SELL_QTY_HARD_CAP`, holding probe $100
mustahil sebesar itu) dan resend sell wajib qty <= holding venue saat ini
(nol oversell/short, pending dipertahankan untuk reconcile/operator);
session pending wajib tanggal sesi race persis (session 9999/non-sesi =
corrupt/halt, bukan softlock pending_block selamanya); `PREDICTED.json`
placeholder/belum bind = live FATAL di `Config.validate` (receipt
non-placeholder + agent_id persis + nonce `mf1:`+40char base32 wajib,
dry-run tetap boleh template).

Fix QC musuh ronde4: pending in-memory melanggar invariant di-quarantine
persisten (`quarantined_pending` + halt-all tersimpan; restart tetap halt,
operator drop-pending per cid lalu unhalt); pending sell qty > holding
tidak terlihat di venue (sent maupun belum) = oversell halt-all eksplisit
(partial terlihat di venue tetap pending_block biasa); string qty/notional
licik (`" 100 "`/`+100`/`1e2`/`1_00`) dinormalisasi kanonis sebelum kirim,
cap $100/simbol tetap keras; `next_order_n` raksasa = corrupt/halt, bukan
crash cid; account `agent_id` diverifikasi ulang sebelum tiap batch kirim
(tidak di-cache seumur proses, extractor anti cherry-pick); nonce bind
wajib lowercase `[a-z2-7]{40}` dan isi order bind terkunci persis template
(BTC-USD buy limit gtc qty 0.0001 limit_price 1), beda = live FATAL.
Tes: 111 unit+hostile hijau (`python3 -m unittest discover -s tests`).

Status jujur: **bind asli terpasang** (`PREDICTED.json` receipt Ed25519
venue, order bind BTC-USD resting @ $1 tidak fill, tidak dicancel);
**nol order race terkirim**. Blocker tersisa:
(1) delay feed Yahoo saat sesi belum terukur (ukur 21:30 WIB di open).
(2) Notional buy saham, bentuk ack/filled, partial, dan
`tradable:false` venue belum teramati tanpa order race pertama.
Commit final ini dibekukan sebelum order race pertama;
`BOT_COMMIT8` = HEAD8 commit final.

Jalanin tes (stdlib saja): `python3 -m unittest discover -s tests -v`
Cek feed: `python3 run_bot.py --feed-check`
Runner operator dry-run: `python3 run_bot.py` (live wajib `--live` +
`BOT_DRY_RUN=0` + `BOT_PROBE=1 BOT_PROBE_USD=100` + binding di atas).
Entrypoint grader: `main.py` menyalin `PREDICTED.json` ke `/output/`.

Lisensi kode repo: MIT (lihat LICENSE). Data feed: lihat batas Yahoo di atas.
