"""Borra todo lo que creo deploy.py (para no dejar recursos sueltos).

    uv run --with boto3 python destroy.py
"""
import json
import os

import boto3
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION", "us-east-2")
session = boto3.Session(region_name=REGION)
account = session.client("sts").get_caller_identity()["Account"]
BUCKET = f"studymate-{account}-{REGION}"


def safe(label, fn):
    try:
        fn()
        print("borrado:", label)
    except ClientError as e:
        print("omitido:", label, "-", e.response["Error"]["Code"])


lam = session.client("lambda")
safe("function url", lambda: lam.delete_function_url_config(FunctionName="studymate"))
safe("lambda", lambda: lam.delete_function(FunctionName="studymate"))

iam = session.client("iam")
safe("politica del rol", lambda: iam.delete_role_policy(RoleName="studymate-lambda-role", PolicyName="studymate-access"))
safe("rol", lambda: iam.delete_role(RoleName="studymate-lambda-role"))

safe("tabla", lambda: session.client("dynamodb").delete_table(TableName="studymate-data"))

s3 = boto3.resource("s3", region_name=REGION)
safe("objetos del bucket", lambda: s3.Bucket(BUCKET).objects.all().delete())
safe("bucket", lambda: s3.Bucket(BUCKET).delete())
