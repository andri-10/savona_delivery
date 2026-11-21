# Customer guide (draft)

> **Draft, P6B.** Customer pages are not built yet: each task gives the API call the page will
> make. Account, sign-in and email settings: [README.md](README.md#accounts).

As a customer you can follow your parcels, see which robot brings them, get the door code for
the locked robot, and tell the campus when you are around to collect.

You only ever see **your own** parcels: those a courier entered for your email address. Asking
for someone else's parcel answers "not found".

## 1. Your parcels

The **Parcels** page lists your parcels, newest first, with their state:

| You see | It means |
|---|---|
| Announced | The courier has entered it; the van is not at the campus yet. |
| At the depot | It is at the campus depot, waiting for a robot. |
| Assigned | It is planned on a robot's next trip. |
| Out for delivery | A robot is bringing it, or waiting outside your building. |
| Delivered | You collected it. |
| Failed | The last attempt failed; it is on its way back to the depot. |
| Closed | Finished without a robot delivery (the page says why). |

Open a parcel to see its **timeline** (every state change, with a short note such as "Not
collected within the wait time"), the courier company, your building, and the estimated time of
arrival once it is planned.

> TODO(frontend): screenshot — parcel list with state badges.
> TODO(frontend): screenshot — parcel detail with the timeline and the robot card.

**In the web app:** TODO(frontend) — parcels list and detail pages.

> **API flow**
> - `GET /api/v1/customer/parcels?state=&page=&size=` → page of `CustomerParcelOut`
>   `{id, tracking_code, state, delivery_method, courier_company, building_name, arrived_at,
>   delivered_at, eta, updated_at}`.
> - `GET /api/v1/customer/parcels/{parcel_id}` → `CustomerParcelDetailOut`: the same plus
>   `timeline: [{state, at, note}]`, `robot` and `access_code_available`. 404 for a parcel that
>   is not yours.

## 2. Robot delivery information

When a robot is assigned to your parcel, the detail page shows:
- the robot's **name and model** (TR3 = open shelves, TR4 = locked compartment);
- your **stop number** on its route (1 = first stop) and the **shelf** your parcel is on;
- its **battery** and, while it drives to you, its **position** on the campus map;
- the **ETA** at your building.

> TODO(frontend): screenshot — live map with the robot on its way.

> **API flow**
> - `robot` in the parcel detail: `{id, name, model, x, y, battery_pct, stop_seq, shelf, eta}`
>   (`x`, `y` in meters in the robot map frame; null when unknown).
> - Map image and calibration: `GET /api/v1/config/map`.
> - Live positions: `robot.position` events on the customer stream, only for robots carrying
>   your parcels while they are out for delivery.

## 3. Messages: "on its way" and "the robot is here"

You get messages in the app's **inbox** (and by email if you switched emails on):

1. **At the depot**: the van arrived with your parcel.
2. **On its way**: the robot left the depot with your parcel. For an open-shelf robot it says
   which shelf. For the TR4 it says to open the parcel in the app to see the **door code**.
3. **The robot is at your building**: go out now. The robot waits only a few minutes, then
   drives on.
4. **Delivered**: you collected it. If you did not take it from an open shelf, contact the
   campus staff.

Other messages: delivery failed, delivery paused, parcel closed, parcel removed by the courier
(see [the glossary](README.md#customer-notifications-inbox)).

> TODO(frontend): screenshot — inbox with unread messages.

**In the web app:** TODO(frontend) — inbox page and unread badge.

> **API flow**
> - `GET /api/v1/customer/notifications?unread_only=true|false&page=&size=` → page of
>   `{id, type, title, body, payload: {parcel_id, robot_id, mission_id, access_code_url},
>   read_at, created_at}`, newest first.
> - `POST /api/v1/customer/notifications/{notification_id}/read` → 204.
> - New messages arrive live as `notification.created` events on the customer stream.
> - `payload.access_code_url` (TR4 only) is the API path of the door code, never the code.

## 4. Door code (TR4)

Parcels that need the locked compartment travel on the TR4. Its door opens with a **6-digit
code** that only you can see:

1. When the robot has left the depot, open the parcel in the app. A **Show door code** button
   appears.
2. At your building, type the code on the robot's keypad and take your parcel.

Rules that keep the code safe:
- The code is never sent by email, never shown in a message or a notification, and never shown
  to the staff.
- It is available only after the robot departed, and only until the robot leaves your stop
  (or the trip ends). Before and after, the app shows nothing.
- Each delivery attempt gets a new code.

> TODO(frontend): screenshot — parcel detail with the door code shown.

> **API flow**
> - Show the button when `access_code_available` is true in the parcel detail.
> - `GET /api/v1/customer/parcels/{parcel_id}/access-code` → `{parcel_id, code, expires_at}`,
>   sent with `Cache-Control: no-store`. Do not cache or store the code in the browser.
> - 404 in every other case (not yours, open shelf, robot not departed yet, stop already
>   left, trip ended), so the answer never tells whether a code exists.

> **Note (B1):** the way a code is attached to a real TR4's mission is not known yet. Today
> locked deliveries run only on the fake robots; with the real robots, locked parcels wait at
> the depot. The code format (6 digits) is also to be confirmed.

## 5. Time windows: when you can collect

Tell the campus when you are usually around. The planner then only sends your parcels during
those times. If you set no window, the planner may send them at any time.

Rules (local campus time, Europe/Rome):
- A window is either **weekly** (e.g. every Monday 10:00–12:00) or for **one date**.
- At most **2 windows per day**.
- Each window lasts at least **2 hours**; the start is before the end.
- Windows of the same day must not overlap.

Saving replaces all your windows at once. A change makes the planner run again shortly.

> TODO(frontend): screenshot — time windows editor (week view).

**In the web app:** TODO(frontend) — time windows page.

> **API flow**
> - `GET /api/v1/customer/time-windows` → `{windows: [{id, weekday | date, start, end}], updated_at}`
>   (`weekday` 0 = Monday; times `HH:MM:SS`).
> - `PUT /api/v1/customer/time-windows` `{windows: [{weekday?, date?, start, end}, …]}`
>   (at most 14) → 200 with the same shape (the stored windows).
>   422 `time_window_invalid`; `details` lists each problem.

## 6. If you miss the robot

1. The robot waits outside your building for a few minutes. If nobody takes the parcel, the
   robot drives on and the attempt counts as **failed**. You get a "Delivery attempt failed"
   message.
2. The parcel rides back to the depot with the robot and is planned again (inside your time
   windows, if you set any).
3. After **2 failed attempts** (the campus setting `PARCEL_RETRY_LIMIT`), the parcel stays at
   the depot **on hold**. You get a "Delivery paused" message. The staff will either:
   - try once more (you get the usual "on its way" message), or
   - **close** it: returned to the sender, handed over at the depot, or lost. You get a
     message with the reason, and the parcel shows **Closed**.

The same happens if a trip is stopped (robot fault, staff stop): the parcel goes back to the
depot and is tried again.

> **Note (B8):** the app cannot yet be sure whether a parcel was taken or the wait simply ran
> out. When in doubt it counts the attempt as failed, never as delivered.

## 7. Live updates

While a page is open, it updates by itself: state changes, the robot's position and new
messages. See [Live updates](README.md#live-updates).

> **API flow:** `GET /api/v1/customer/stream?token=…` sends `parcel.updated`,
> `parcel.removed`, `robot.position` and `notification.created` events about your parcels only.

## 8. Change your building

In your profile you can choose another building. Deliveries planned after the change go to the
new building. See [Profile](README.md#profile-and-email-notifications).
