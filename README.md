# Line-Up

A local barbershop walk-in queue built with Flask, SQLite, and plain HTML/CSS.

## Run locally

Run these from the project folder. Because this folder's name contains `!!!`
(which zsh treats specially), do **not** retype the path by hand — `cd` into
the folder from your file manager or use tab-completion / quotes.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m flask --app app run --port 5001
```

> **Note:** macOS uses port 5000 for the AirPlay Receiver, which makes the
> default Flask port fail with "Address already in use". This project runs on
> port **5001** to avoid that. (Alternatively, turn off AirPlay Receiver in
> System Settings → General → AirDrop & Handoff and use the default port.)

- Customer check-in at [localhost:5001](http://127.0.0.1:5001/). Enter a name and select a service, then keep the ticket page open to check your position.
- Barber dashboard at [localhost:5001/barber](http://127.0.0.1:5001/barber). Refresh to see new arrivals and mark a customer complete to advance the queue.

Both pages offer English, Español, and Kreyòl Ayisyen. The first visit uses the browser's preferred supported language. Edit the labels in `translations.py`. SQLite creates `instance/queue.sqlite3` on the first queue request.

This starter is for local testing with sample names. Add barber authentication before exposing it to customers. Phone numbers, payments, SMS, estimated wait times, and automatic updates are future features.
