# Courier guide (draft)

> **Draft, P6B.** Courier pages are not built yet: each task gives the API call the page will
> make. Account, sign-in and email settings: [README.md](README.md#accounts).

As a courier you tell the campus when your van is coming, list the parcels on board, and
confirm when the van is at the depot. From then on the campus staff and the robots take over.
Couriers get no notifications from the app; you see your arrivals and their parcels.

All courier actions that create or change something need an **`Idempotency-Key`** header (see
[Safe retries](#safe-retries)).

## 1. Announce a van arrival

Do this as soon as you know when you will reach the campus.

1. Open **Arrivals** → **New arrival**.
2. Enter the expected time. Optional: the vehicle plate and a note for the depot staff.
3. Save. The arrival is **expected**.

> TODO(frontend): screenshot — new arrival form (expected time, plate, note).

**In the web app:** TODO(frontend) — arrivals list and new-arrival form.

> **API flow**
> - `POST /api/v1/courier/van-arrivals` + header `Idempotency-Key: <uuid>`
>   `{expected_at, vehicle_plate?, note?}` → 201 `VanArrivalOut`
>   `{id, status: "expected", expected_at, arrived_at: null, vehicle_plate, note, parcel_count, created_at}`.
> - Send `expected_at` in UTC with the offset (`2026-11-20T10:00:00Z`); the page converts the
>   courier's local time. Plate up to 20 characters, note up to 500.
> - Your arrivals, newest first: `GET /api/v1/courier/van-arrivals?status=expected|arrived&page=&size=`.
> - One arrival with its parcels: `GET /api/v1/courier/van-arrivals/{arrival_id}`
>   (404 for another courier's arrival).

## 2. Enter the parcels

Add the parcels to the arrival, one row per parcel:

| Field | Rule |
|---|---|
| Tracking code | 3–64 characters: letters, digits, `.`, `_`, `-`. |
| Recipient email | The customer's email. |
| Needs the locked compartment | Tick it for valuable parcels: only the TR4 robot can deliver them. |
| Weight (kg) | Up to 30 kg. Open shelves (TR3) take up to 10 kg. |

You can enter up to 200 parcels at once, typed or from a CSV file with the columns
`tracking_code,recipient_email,requires_locked,weight_kg`.

What the system does:
- **Duplicates**: a tracking code that your company already entered (in any arrival, or twice
  in the same list) is not added again. The answer lists it under "duplicates". Duplicates are
  checked per company name.
- **Recipient matching**: the email is matched to a customer with a confirmed account. If none
  matches, the parcel is kept but cannot be delivered yet: the campus staff get an alert, and
  the parcel is linked as soon as that customer signs up and confirms the email.
- Parcels added **after** you confirmed the arrival go straight to the depot (they are
  planned at once).

> TODO(frontend): screenshot — arrival detail with the parcel table, the CSV import and the
> duplicates message.

**In the web app:** TODO(frontend) — arrival detail page with parcel entry.

> **API flow**
> - `POST /api/v1/courier/van-arrivals/{arrival_id}/parcels` + `Idempotency-Key`
>   `{parcels: [{tracking_code, recipient_email, requires_locked, weight_kg}, …]}` (1–200 rows;
>   the page parses the CSV itself) → 201 `{created: [IntakeParcelOut…], duplicates: [codes]}`.
>   `IntakeParcelOut.customer_matched` is false when no confirmed customer has that email.
> - 404 for another courier's arrival; 422 for a bad row (e.g. weight over 30).

## 3. Confirm the van is at the depot

When you are at the depot, confirm the arrival.

- All the arrival's parcels become **at the depot**.
- Each customer gets a "Your parcel is at the campus depot" message.
- The planner runs within a few seconds and starts assigning parcels to robots.

> TODO(frontend): screenshot — arrival detail with the "Arrived" button.

> **API flow**
> - `POST /api/v1/courier/van-arrivals/{arrival_id}/arrive` + `Idempotency-Key` → 200
>   `VanArrivalOut` with `status: "arrived"` and `arrived_at`.
> - 409 `already_arrived` when it was already confirmed (with a new key).

## 4. Correct mistakes

While the arrival is still **expected** you can:
- **Remove one parcel** entered by mistake. The customer, if already linked, gets a "Parcel no
  longer expected" message naming your company.
- **Cancel the whole arrival**: the arrival and all its parcels are removed; linked customers
  get the same "no longer expected" message.

After the van has arrived, neither is possible (409 `already_arrived`): ask the campus staff.
They can close a parcel at the depot (for example "returned to sender").

> **API flow**
> - `DELETE /api/v1/courier/van-arrivals/{arrival_id}/parcels/{parcel_id}` → 204.
>   404 `not_found` ("Parcel not found in this arrival"); 409 `already_arrived`.
> - `DELETE /api/v1/courier/van-arrivals/{arrival_id}` → 204. 409 `already_arrived`.

## Safe retries

Mobile networks drop requests. Every courier POST carries an `Idempotency-Key` (any unique text
of 8–128 characters; a UUID is fine), created once per action:

- Retrying with the **same key and the same content** returns the first answer; nothing is
  done twice (for example, no duplicate arrival).
- Reusing a key for **different content** answers 409 `idempotency_conflict`.
- Keys are remembered for 24 hours.

> **API flow:** the page creates the key when the user presses the button and keeps it until
> it gets an answer (also across retries after a timeout).

## Company name

Duplicates are detected per company name. Keep it the same as on the parcels' labels; change it
in your profile (`PATCH /api/v1/me` `{company_name}`) only if your company really changed.
