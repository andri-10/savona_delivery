# Project brief: Interface for robot-based last-mile delivery in Savona Campus

University of Genoa, Savona Campus. University project, about 8 weeks, two developers.
Source: `docs/source/project_brief.pdf` (this file restates it; requirement IDs are ours).

## Setting
- The Savona Campus is fully pedestrian. Couriers' vans unload parcels at a **depot** (the green ELEMS Lab building, with PV panels and robot charging).
- A **heterogeneous robot fleet** delivers parcels from the depot to **delivery points outside the campus buildings**. Customers walk out and collect them.
- Some robots have **open shelves** (TR3), one has a **locked compartment** opened with a code (TR4).
- An **event-triggered planner** (see `02-planning-algorithm.md`) decides which robot takes which parcels, in which order, and when robots charge.
- The app is a **web application** now; the backend must be ready for a mobile app later (clean REST API, token auth, no server-rendered pages).

## Notification events (core)
| ID | Event | Requirement |
|---|---|---|
| EV-1 | Delivery van arrival | The courier announces an **expected** or **actual** arrival at the depot and enters information about the parcels being delivered. |
| EV-2 | Robot departure for delivery | When a robot is assigned to a parcel and is about to start, the customer is notified that the parcel is on its way. If the robot has a closed compartment, the customer also receives the **code** to open it. |

## Users and interfaces

### A. Courier
| ID | Requirement |
|---|---|
| CO-1 | Notify the system that they are about to arrive or have arrived at the depot. |
| CO-2 | Enter or submit information about the parcels they are carrying. |

### B. Customer (sees only their own data)
| ID | Requirement |
|---|---|
| CU-1 | View their own parcels and current delivery status. |
| CU-2 | View the robot delivery information once a robot is assigned to their parcel. |
| CU-3 | Receive a notification when the robot carrying their parcel is about to depart. |
| CU-4 | Receive the access code when the parcel is delivered by a robot with a closed compartment. |
| CU-5 | Enter or update their preferred delivery time windows. |

### C. Admin
| ID | Area | Must show |
|---|---|---|
| AD-1 | Parcel monitoring | Parcel ID and customer; current location (depot, out for delivery, delivered); delivery method (closed or open compartment); robot assignment and delivery info |
| AD-2 | Customer monitoring | Customer and delivery building; associated parcels; preferred time windows |
| AD-3 | Energy (EMS) monitoring | Technical characteristics of the energy equipment; robot battery levels and battery info; general energy state where data exists |
| AD-4 | Fleet monitoring | Operational status (idle, charging, delivering); battery; speed; location and route; mission status |
| AD-5 | Planning monitoring | Current planning status (execution time, last update); planned missions, robot-task assignments, schedules; KPIs when available (delays, utilization, completion rate) |

## Expected outcome (from the meeting)
- A **working demo with the real robots**, built as a baseline that can be extended later.
- Deliverables: source code, the running website, and a **user manual**.
- Hosting: local first, then free servers; real servers maybe later.

## Not our job
- Robot navigation or programming (robots already navigate autonomously; we only send missions).
- The planning algorithm itself (a PhD student owns it; we call it and show its results).
- A real EMS (does not exist yet; use fixed values).
