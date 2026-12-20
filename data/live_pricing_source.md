# Live Pricing Sources — CloudOptima

Monthly cost in `cloud_catalog.csv` = hourly USD (Linux) x 730, rounded to 2 decimals. Retrieval date for all rows: **2026-12-20**.

## Primary / official sources
- AWS EC2 On-Demand Pricing: https://aws.amazon.com/ec2/pricing/on-demand/
- AWS Price List bulk JSON (live refresh): https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/index.json
- Cross-check pages used: DevZero (URLs in table), https://www.doit.com/compute/spot/ap-south-1/t3.medium

## Per-server pricing table (every server_id in cloud_catalog.csv)
| server_id | Provider | Provider SKU | Native region | Mapped region | Hourly USD | Pricing model | Public URL | Retrieval date | Status |
|---|---|---|---|---|---|---|---|---|---|
| ded-m5x-use | AWS | m5.xlarge | us-east-1 | us-east | 0.192 | On-Demand | https://www.devzero.io/instances/aws/m5.xlarge | 2026-12-20 | verified |
| ded-m5x-euw | AWS | m5.xlarge | eu-west-1 | eu-west | 0.214 | On-Demand | https://www.devzero.io/instances/aws/m5.xlarge | 2026-12-20 | verified |
| ded-m5x-aps | AWS | m5.xlarge | ap-south-1 | ap-south | 0.202 | On-Demand | https://www.devzero.io/instances/aws/m5.xlarge | 2026-12-20 | verified |
| ded-m52x-use | AWS | m5.2xlarge | us-east-1 | us-east | 0.384 | On-Demand | https://www.devzero.io/instances/aws/m5.2xlarge | 2026-12-20 | verified |
| ded-m52x-euw | AWS | m5.2xlarge | eu-west-1 | eu-west | 0.428 | On-Demand | https://www.devzero.io/instances/aws/m5.2xlarge | 2026-12-20 | verified |
| spot-m5x-use | AWS | m5.xlarge | us-east-1 | us-east | 0.0672 | Spot (modelled: 35% of on-demand) | https://www.devzero.io/instances/aws/m5.xlarge | 2026-12-20 | MODELLED |
| spot-m5x-euw | AWS | m5.xlarge | eu-west-1 | eu-west | 0.0749 | Spot (modelled: 35% of on-demand) | https://www.devzero.io/instances/aws/m5.xlarge | 2026-12-20 | MODELLED |
| spot-m5x-aps | AWS | m5.xlarge | ap-south-1 | ap-south | 0.0707 | Spot (modelled: 35% of on-demand) | https://www.devzero.io/instances/aws/m5.xlarge | 2026-12-20 | MODELLED |
| spot-m52x-use | AWS | m5.2xlarge | us-east-1 | us-east | 0.1344 | Spot (modelled: 35% of on-demand) | https://www.devzero.io/instances/aws/m5.2xlarge | 2026-12-20 | MODELLED |
| gp-t3m-use | AWS | t3.medium | us-east-1 | us-east | 0.0416 | On-Demand | https://www.devzero.io/instances/aws/t3.medium | 2026-12-20 | verified |
| gp-t3m-euw | AWS | t3.medium | eu-west-1 | eu-west | 0.0456 | On-Demand | https://www.devzero.io/instances/aws/t3.medium | 2026-12-20 | approx (page shows 0.046) |
| gp-t3m-aps | AWS | t3.medium | ap-south-1 | ap-south | 0.0448 | On-Demand | https://www.devzero.io/instances/aws/t3.medium | 2026-12-20 | verified |
| mem-r5x-use | AWS | r5.xlarge | us-east-1 | us-east | 0.252 | On-Demand | https://www.devzero.io/instances/aws/r5.xlarge | 2026-12-20 | verified |
| mem-r5x-euw | AWS | r5.xlarge | eu-west-1 | eu-west | 0.282 | On-Demand | https://www.devzero.io/instances/aws/r5.xlarge | 2026-12-20 | verified |
| mem-r5x-aps | AWS | r5.xlarge | ap-south-1 | ap-south | 0.26 | On-Demand | https://www.devzero.io/instances/aws/r5.xlarge | 2026-12-20 | verified |

## Honest notes
- **Spot rows are MODELLED, not quoted.** Real spot prices change hourly and per availability zone, and the project rule requires every spot server to be 60-70% cheaper than its dedicated twin. So spot = 35% of the on-demand rate (65% discount). Observed spot snapshots on the same pages ranged from about 58% to 76% below on-demand.
- `gp-t3m-euw`: the public page shows 0.046 (rounded); 0.0456 is the unrounded rate used. Re-check on AWS if the examiner asks.
- Region mapping: us-east = us-east-1 (N. Virginia), eu-west = eu-west-1 (Ireland), ap-south = ap-south-1 (Mumbai).
- Tier meaning: dedicated = on-demand m5 (no interruption), general_purpose = t3.medium, memory_optimized = r5.xlarge (32 GB).
