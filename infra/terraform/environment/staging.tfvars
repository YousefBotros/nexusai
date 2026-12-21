# terraform init -backend-config="bucket=<state bucket>" -backend-config="prefix=env/staging"
# terraform apply -var-file=staging.tfvars -var=project_id=<project> -var=alert_email=<you>
environment         = "staging"
subnet_cidr         = "10.10.0.0/24"
deletion_protection = false
state_machine_type  = "e2-micro" # Redis and Qdrant for a test corpus fit in 1 GB
parked              = false      # true between releases: see the variable's description
