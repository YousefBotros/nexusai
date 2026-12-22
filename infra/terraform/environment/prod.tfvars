# terraform init -backend-config="bucket=<state bucket>" -backend-config="prefix=env/prod"
# terraform apply -var-file=prod.tfvars -var=project_id=<project> -var=alert_email=<you>
environment               = "prod"
subnet_cidr               = "10.20.0.0/24"
deletion_protection       = true
db_point_in_time_recovery = true
state_machine_type        = "e2-small"
