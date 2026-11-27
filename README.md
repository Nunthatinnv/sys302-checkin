# CheckIn: class attendance on AWS (SYS-302 project)

Author: Nunthatinn Veerapaiboon

A class attendance system with rotating QR codes, deployed on AWS (Learner Lab) for high availability and auto scaling.

## Features
- **Teacher dashboard:** create courses with rosters and start a session. The live page shows the projector QR, real-time counts (present / on time / late / absent), the arrivals feed and a "not yet here" list.
- **Rotating QR code:** the 6-digit code changes every 30 s, so a photo of the code sent to a group chat stops working quickly.
- **Device binding (anti buddy-punching):** a student ID's first check-in in a course pairs it with that phone (a random device token in the browser). After that the ID works only from that phone, and that phone only for that ID, until the lecturer resets the pair. The check-in and both bindings are written in one DynamoDB transaction.
- **Spot check:** one click on the live page picks 3 random checked-in students for the lecturer to call out, to catch proxies.
- **Roster checks and late detection:** IDs not on the roster are rejected. Check-ins after the "late after N min" cutoff are marked late.
- **Course report:** per-student attendance rate (rows under 80% are highlighted), plus CSV export.
- **Visible infrastructure:** every page footer shows the EC2 instance ID and AZ that served it.

## Architecture
```
Students / Teacher ──HTTP──> Application Load Balancer (2 AZs)
                                   │
                    ┌──────────────┴──────────────┐
               EC2 (us-east-1a)              EC2 (us-east-1b)      ← Auto Scaling group 2–4, CPU target 50%
                    └──────────────┬──────────────┘
                                   │ (LabInstanceProfile)
                             DynamoDB table "checkin-attendance" (on-demand, multi-AZ)
                             CloudWatch (ALB / ASG / DynamoDB metrics, dashboard)
```
The web tier is stateless: data is in DynamoDB, and the login cookie is signed with a shared SECRET_KEY. Any instance can serve any request, so instances can be added or lost freely.

## Run locally
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
ADMIN_KEY=admin DEMO_MODE=1 python app.py      # in-memory store, http://localhost:5000
pip install pytest "moto[dynamodb]" && pytest -q
```

## Environment variables
| Var | Meaning |
|---|---|
| `STORE` | `memory` (default) or `dynamodb` |
| `TABLE_NAME` | DynamoDB table (partition key `pk`, sort key `sk`, both String) |
| `AWS_REGION` | `us-east-1` |
| `ADMIN_KEY` | teacher login password |
| `SECRET_KEY` | session-cookie signing key; **must be the same on all instances** |
| `DEMO_MODE` | `1` enables `/demo/cpu?ms=300` for the scaling demo |
| `TZ` | `Asia/Bangkok` for local timestamps |

## Deploy
`deploy/user-data.sh` is the EC2 launch-template user data. It installs the app from this repo into a venv and runs gunicorn on port 5000 under systemd (`deploy/checkin.service`). Health check path: `/health`.

## Load test (scaling demo)
```bash
pip install locust
ADMIN_KEY=<key> SESSION_ID=<code> locust -f loadtest/locustfile.py --host http://<ALB-DNS>
```
