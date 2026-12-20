# סורק מניות

סורק שרץ ב-GitHub Actions כל 5 דקות בימי מסחר, מוצא מניות אמריקאיות שזינקו עם נפח חריג, ושולח התראה לטלגרם.

- `config.json`: הקריטריונים ותדירות הסריקה.
- `data/latest.json`: הסריקה האחרונה.
- `data/alerts.json`: כל ההתראות, עם המחיר ברגע ההתראה, השיא מאז והמחיר האחרון.

סודות (Settings → Secrets and variables → Actions): `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
