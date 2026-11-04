# The planning algorithm (ITSC2026 paper)

Source: `docs/source/ITSC2026_planner_paper.pdf`, "Charging and Last-Mile Delivery Optimization for Autonomous Mobile Robots via an Event-Triggered Planning Algorithm" (Tessore, Bozzi, Pasquale, Siri).

**Ownership:** the real planner is Python code written by a PhD student and runs as a **separate service**. We do not implement or change it. We (a) send it the system state, (b) validate and execute its decisions, (c) show its results to admins. Until it is available we use our own **reference planner** that follows the same steps (see the `planner-integration` skill).

## Objectives
Minimize customer waiting time, minimize total delivery travel time, and use renewable energy well (charge when energy is cheap/green).

## Triggers (event-triggered, not periodic)
The planner runs when one of these happens:
1. New parcels arrive at the depot (courier confirms van arrival).
2. A robot arrives at the depot or at a delivery destination.
3. A robot's battery drops below the energy threshold.
4. A charging operation completes.

We add: a customer changes time windows (debounced), and a manual admin trigger (debug).
If no robot is idle, the run does nothing and waits for the next trigger.

## Inputs
- **Buildings** B with coordinates (x, y); depot = building 0. Distances δ between buildings.
- **Customers**: building, time window [t_start, t_end] (each customer: at most 2 windows per day, each at least 2 h long).
- **Parcels**: arrival time at depot, customer, `requires_locked` (λ = 1 if it must go in a locked compartment), at depot or not (γ).
- **Robots**: payload n (number of parcels), speed v, consumption while waiting ζʷ and moving ζᵐ, charging power w, has locked compartment l, state s ∈ {idle, delivering, charging}, energy e.
- **EMS level** L(t) ∈ {1..4} at planning time t, each level has e_min(L) and e_max(L).

## Steps per run
Delivery assignment runs **twice**: first for parcels needing the locked compartment (only robots with l = 1), then for standard parcels (all idle robots). Then charging assignment.

1. **Preprocessing**
   - Keep parcels at the depot whose customer's time window contains t.
   - Capacity N = sum of payloads of idle robots.
   - If N ≥ number of eligible parcels: take all, pick robots by decreasing payload until capacity covers them.
   - Else: take all idle robots and the N oldest parcels (by arrival time).
2. **Clustering**: split the parcels into as many groups as selected robots, each group ≤ that robot's payload, minimizing the sum of pairwise distances inside groups (an integer program in the paper).
3. **TSP** per cluster: shortest closed tour depot → buildings → depot. With at most 3 stops this is solvable exactly by trying all permutations.
4. **Robot-route assignment**
   - Sort robots by payload, then energy (both decreasing).
   - Sort routes by number of parcels, then length (both decreasing).
   - Give each robot the first route that fits its payload and its energy, where required energy E = ζᵐ · (route length / v).
5. **Charging assignment** (for robots still idle): if e ≤ e_min(L(t)) → charge up to e_max(L(t)). Estimated duration = (e_max − e) / w · (1 + ε).

## Savona case-study parameters (simulation values from the paper)
| Parameter | Value |
|---|---|
| Fleet | 3 robots: 2 identical open-shelf robots (3 shelves × 1 parcel, ≤ 10 kg each) + 1 robot with a locked compartment |
| Speed | 0.8 m/s (constant) |
| Battery capacity | 537 Wh |
| Charging power | 512 W |
| Consumption | 1.4 Wh/min moving, 1 Wh/min waiting |
| Locked robot capacity (paper) | 2 parcels in the compartment, one delivery group at a time |
| Demand | ~250 users, ~125 parcels/day |
| EMS | 4 levels, 2-hour slots |

**Table I (energy convenience levels)**

| L(t) | e_min [Wh] | e_max [Wh] | e_min % of 537 | e_max % of 537 |
|---|---|---|---|---|
| 1 | 27 | 402 | 5 % | 75 % |
| 2 | 54 | 456 | 10 % | 85 % |
| 3 | 81 | 510 | 15 % | 95 % |
| 4 | 107 | 537 | 20 % | 100 % |

Use these as the seed for `EnergySetting` (fixed values; no real EMS exists).
Note: the manuals give the real battery as 24 V × 24 Ah ≈ 576 Wh, and max speed 1.2 m/s. Store real hardware values on `Robot`, and send the planner what it expects (agree with the PhD student).

## KPIs from the paper (show on the admin planning page)
- Average parcel **waiting time**: from arrival at the depot to robot arrival at the building (overall, and per class open/locked).
- **Travel time** per robot and for the fleet.
- **Undelivered** parcels (%) and **failed** deliveries.
- **Charging time per EMS level**.
Also from the brief: delivery delays, resource utilization, mission completion rate, planner execution time, last update.

## Baseline
The paper compares against a random baseline. The meeting said we do **not** need it in the app (Q15).
