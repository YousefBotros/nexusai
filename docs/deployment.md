# Deploying NexusAI to Google Cloud

How to set up, release, roll back, park and remove the Google Cloud deployment. Why it is
shaped this way, and what it costs: [ADR-0017](adr/0017-celery-hosting.md) (the worker) and
[ADR-0018](adr/0018-hosting-and-cost.md) (everything else). To run the production images on one
machine instead, see "Production images" in the README.

Nothing here runs by itself. The deploy workflow does nothing until the repository variable
`DEPLOY_ENABLED` is `true`, and every step below that creates or changes a cloud resource is a
command someone types.

## What runs where

| Piece | Google Cloud resource (per environment `<env>` = `staging` or `prod`) |
|---|---|
| API | Cloud Run service `nexusai-api-<env>` |
| UI | Cloud Run service `nexusai-ui-<env>` (one instance at most: sessions are in memory) |
| Mock ERP (demos) | Cloud Run service `nexusai-mock-erp-<env>` (Terraform `mock_erp`) |
| Celery worker and beat | Cloud Run worker pool `nexusai-worker-<env>` (one instance) |
| Migrations | Cloud Run job `nexusai-migrate-<env>` |
| Postgres | Cloud SQL `nexusai-<env>` (private IP, TLS) |
| Redis and Qdrant | VM `nexusai-<env>-state` (no public IP) |
| Uploaded files | Bucket `<project>-nexusai-<env>-uploads`, mounted at `/data/storage` |
| Images | Artifact Registry `nexusai` (shared by both environments) |

## One-time setup

You need a Google Cloud project with billing enabled, `gcloud` signed in as a project owner,
Terraform 1.9 or newer (or `docker run hashicorp/terraform:1.17.3`), and `gh` signed in to
GitHub. The commands assume:

```
export PROJECT=<project id> REGION=us-central1 REPO=<owner>/<repo>
```

**1. A bucket for Terraform state** (private, versioned, so a bad apply can be undone):

```
gcloud storage buckets create gs://$PROJECT-tfstate --project $PROJECT --location $REGION \
  --uniform-bucket-level-access --public-access-prevention
gcloud storage buckets update gs://$PROJECT-tfstate --versioning
```

**2. Project-wide resources** (APIs, image registry, GitHub identity, budget alert):

```
cd infra/terraform/shared
cp terraform.tfvars.example terraform.tfvars   # fill it in; it is git-ignored
terraform init -backend-config="bucket=$PROJECT-tfstate"
terraform apply
terraform output                                # values for step 5
```

**3. An environment.** Staging first. Repeat with `prod` (and `prod.tfvars`) when you want
production:

```
cd ../environment
terraform init -backend-config="bucket=$PROJECT-tfstate" -backend-config="prefix=env/staging"
terraform apply -var-file=staging.tfvars -var=project_id=$PROJECT -var=alert_email=<you> \
  -var=registration_enabled=true
```

`registration_enabled=true` opens self-service sign-up for step 7 only. It is not saved
anywhere, so the next apply without it closes sign-up again; that is the default. Use
`terraform init -reconfigure` with the other prefix when switching environments. The services
start on a placeholder image; the first deploy replaces it.

**4. The provider keys.** Terraform creates these secrets with a placeholder and never sees
the real values. Add each key as a new version; nothing prints it:

```
read -rs KEY && printf %s "$KEY" | gcloud secrets versions add nexusai-staging-gemini-api-key --data-file=- --project $PROJECT; unset KEY
read -rs KEY && printf %s "$KEY" | gcloud secrets versions add nexusai-staging-jina-api-key --data-file=- --project $PROJECT; unset KEY
```

**5. GitHub.** Create the environments, and require your approval for production:

```
gh api -X PUT repos/$REPO/environments/staging
echo "{\"reviewers\": [{\"type\": \"User\", \"id\": $(gh api user --jq .id)}]}" \
  | gh api -X PUT repos/$REPO/environments/production --input -
```

Then set the variables. None of these is a secret. The values come from `terraform output`
in `shared`:

```
gh variable set GCP_PROJECT_ID --body $PROJECT
gh variable set GCP_REGION --body $REGION
gh variable set GCP_WIF_PROVIDER --body "<workload_identity_provider>"
gh variable set GCP_DEPLOY_SA --env staging --body "<deployer_service_accounts.staging>"
gh variable set NAME_SUFFIX --env staging --body staging
gh variable set GCP_DEPLOY_SA --env production --body "<deployer_service_accounts.production>"
gh variable set NAME_SUFFIX --env production --body prod
```

**6. The first deploy.** The smoke accounts cannot exist before the app does, so the first
deploy of an environment is started by hand with `bootstrap`. It is gated on readiness and the
UI page only:

```
gh variable set DEPLOY_ENABLED --body true
gh workflow run deploy.yml -f bootstrap=true
```

Approve production in GitHub (Actions → the run → Review deployments) when staging has passed.

**7. The organization and the smoke accounts**, once per environment. Register the demo
organization; its name decides its expense policy, and `AcmeBank` has one. Then add a
dedicated org admin for the smoke test, and let the smoke script create its employee and
department:

```
API=$(gcloud run services describe nexusai-api-staging --region $REGION --format 'value(status.url)')
curl -fsS -X POST $API/api/v1/auth/register -H 'content-type: application/json' \
  -d '{"organization_name":"AcmeBank","email":"<you>","password":"<strong password>","full_name":"<you>"}'
# sign in as yourself, then POST /api/v1/users with roles ["org_admin"] for the smoke admin
export SMOKE_ADMIN_EMAIL=... SMOKE_ADMIN_PASSWORD=... SMOKE_EMPLOYEE_EMAIL=... SMOKE_EMPLOYEE_PASSWORD=...
scripts/smoke_cloud.sh setup $API
scripts/smoke_cloud.sh run $API     # the full journey, by hand, once
```

Give the deploy workflow the same accounts. Then close sign-up: apply without
`registration_enabled`, and deploy again so the change is served (see "Changing a setting"):

```
gh variable set SMOKE_ADMIN_EMAIL --env staging --body "$SMOKE_ADMIN_EMAIL"
gh variable set SMOKE_EMPLOYEE_EMAIL --env staging --body "$SMOKE_EMPLOYEE_EMAIL"
printf %s "$SMOKE_ADMIN_PASSWORD" | gh secret set SMOKE_ADMIN_PASSWORD --env staging
printf %s "$SMOKE_EMPLOYEE_PASSWORD" | gh secret set SMOKE_EMPLOYEE_PASSWORD --env staging
terraform apply -var-file=staging.tfvars -var=project_id=$PROJECT -var=alert_email=<you>
gh workflow run deploy.yml
# once it has passed: sign-up must now be refused
curl -s -o /dev/null -w '%{http_code}\n' -X POST $API/api/v1/auth/register \
  -H 'content-type: application/json' -d '{}'          # 403
```

Open sign-up on a public URL lets anyone create organizations that share the daily provider
budget, or take the demo organization's name first. That is why it is closed here.

## Releasing

Merge to `main`. CI runs; if it passes, the deploy workflow:

1. builds the four images once, and pushes them tagged with the commit and referenced by
   digest;
2. **staging:** runs the migration job, deploys new API, UI and mock ERP revisions with no
   traffic, runs the smoke test against their tagged URLs, moves traffic, and updates the
   worker;
3. **production:** waits for your approval, then does the same with the same digests.

The smoke test (`scripts/smoke_cloud.py`) covers the whole journey:

- sign in as both smoke accounts;
- upload a one-paragraph note with a random code word, classify it and wait until it is
  indexed;
- ask for the code word and require an answer that contains it and cites the note;
- file a $18.50 taxi claim, approve it as the admin, and require that it reached the ERP;
- delete the note.

It costs well under a cent per run. If any step fails, traffic does not move and production is
not touched.

**Migrations must keep the previous release working.** Traffic moves only after the migration
has run, and a rollback does not undo it. Add columns and tables in one release; stop using
and drop the old ones in a later release (expand, then contract).

## Changing a setting

Terraform owns each service's settings; the deploy workflow owns which revision gets traffic.
So a `terraform apply` that changes a setting creates a new revision that **serves nothing
yet**: the running revision keeps its old settings. Run the deploy workflow again
(`gh workflow run deploy.yml`) to serve the change. It reuses the commit's images, runs the
smoke test against the new revision and moves traffic. This applies to every Terraform
setting: sign-up, token caps, `extra_env`, instance counts on the API and UI.

Two changes take effect at once: `parked`, and the worker's settings, because the worker pool
has no traffic to move.

## Rolling back

```
export GCP_PROJECT_ID=$PROJECT GCP_REGION=$REGION
scripts/rollback_cloud.sh prod --list          # releases still deployed: sha-<commit>
scripts/rollback_cloud.sh prod <full commit sha>
```

The API, UI and mock ERP move back to that release's revisions, which are still deployed, so
this takes seconds. The worker is redeployed with that release's image, which takes about a
minute. Every check runs before the first change, so a rollback that cannot complete changes
nothing. The registry keeps the last 10 versions of each image, which is how far back you can
go. Rehearse it on staging after the first few releases.

## Settings and secrets

The API and the worker get the same settings. The UI gets only `UI_ENV`, `UI_API_BASE_URL` and
`UI_COOKIE_SECURE`, and no secret.

| Setting | Where it comes from |
|---|---|
| `APP_ENV=prod`, `SECURITY_STATE_BACKEND=redis`, `STORAGE_ROOT`, `QDRANT_URL`, `ERP_BASE_URL`, `GEMINI_DAILY_TOKEN_CAP`, `JINA_DAILY_TOKEN_CAP`, `REGISTRATION_ENABLED`, `LOG_LEVEL` | Terraform variables, plain environment variables |
| `TRUSTED_PROXY_HOPS=1` (API) | Terraform: Cloud Run's front end appends the caller's address |
| `WORKER_BEAT=1`, `CELERY_CONCURRENCY=2` (worker) | Terraform (ADR-0017) |
| `DATABASE_URL`, `REDIS_URL`, `QDRANT_API_KEY`, `JWT_SECRET_KEY`, `METRICS_TOKEN`, `ERP_API_KEY` | Secret Manager, generated by Terraform |
| `GEMINI_API_KEY`, `JINA_API_KEY` | Secret Manager, added by you (setup step 4) |
| Anything else | `extra_env` in the tfvars, e.g. `{ SENTRY_RELEASE = "..." }` (plain values only) |

Each workload reads only the secrets it uses; the UI reads none.

**Rotating a secret.** For a provider key, add a new version (setup step 4). For a generated
secret, replace it: `terraform apply ... -replace='random_password.generated["jwt"]'`. Running
instances keep the value they started with; run the deploy workflow again so new revisions read
the new version.

Three generated secrets are shared with something that does not read `latest` on its own,
so rotating them causes a short break:

- the database password, which Terraform changes together with the Cloud SQL user;
- the Redis password (`redis`) and the Qdrant key (`qdrant`), which the state VM reads only
  when its service starts. After the apply, restart it, and then deploy:

```
gcloud compute ssh nexusai-<env>-state --zone ${REGION}-b --tunnel-through-iap \
  --command 'sudo systemctl restart nexusai-state'
gh workflow run deploy.yml
```

## Parking and removing

**Park** an environment when nobody is using it (this one takes effect at once). This stops the database, the VM and the
worker and keeps all data; parked, it costs about $5 a month (ADR-0018):

```
terraform apply -var-file=staging.tfvars -var=project_id=$PROJECT -var=alert_email=<you> -var=parked=true
```

Unpark with `parked=false` before a release. A deploy to a parked environment fails its smoke
test, which also keeps production unchanged.

**Remove** an environment completely with `terraform destroy` and the same variables. Staging
has `deletion_protection = false`; for production, apply with `-var=deletion_protection=false`
first. Destroying deletes the database and its backups.

## When something fails

| Symptom | Look at |
|---|---|
| Deploy stops at "Migrate" | `gcloud run jobs executions list --job nexusai-migrate-<env> --region $REGION`, then its logs. Nothing else changed. |
| Smoke test fails | The step name is in the log (`smoke: FAIL at <step>`). Traffic did not move. API logs: `gcloud logging read 'resource.labels.service_name="nexusai-api-<env>"' --limit 50` |
| Smoke fails at `ingestion` | The worker's logs (Cloud Run → Worker pools → `nexusai-worker-<env>` → Logs); dead letters: `GET /api/v1/failed-tasks` |
| Readiness reports Redis or Qdrant | The state VM: `gcloud compute ssh nexusai-<env>-state --tunnel-through-iap`, then `docker ps` and `docker logs redis` / `docker logs qdrant` |
| Budget email | Billing → Reports, grouped by service. The token caps bound the provider spend; park what is not in use. |

## Checked live in P10-06

These were designed from the documentation and need the first live deployment to confirm:

- the hop count (`TRUSTED_PROXY_HOPS=1`) against Cloud Run's real `X-Forwarded-For`;
- that the deployer's job-level and worker-pool-level roles are enough to run
  `jobs execute --wait` and `worker-pools deploy`;
- the smallest worker size the platform accepts, if the owner wants it smaller;
- that the state VM pulls its images through Cloud NAT, serves Redis and Qdrant to the subnet,
  and brings both back after a reboot (`gcloud compute instances reset`) and after
  `systemctl restart nexusai-state`;
- that an upload is written through the Cloud Storage mount (`uid=10001`) and read by the
  worker;
- that `gcloud artifacts docker images describe` returns the digest the deploy workflow reuses.
