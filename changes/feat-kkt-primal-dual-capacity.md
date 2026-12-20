---
agent: minor
---

Replace the hardcoded `3.0/h` wake-rate target with KKT primal-dual physical capacity dynamics (`lambda_cap = min(lambda_budget, lambda_calls, lambda_aimd, lambda_serial)`), online AIMD rate-limit discovery for subscription backends, and shadow-price-coupled marginal wake cost wired directly into `Life`.
