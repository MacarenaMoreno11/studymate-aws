"""Despliega StudyMate en tu cuenta de AWS con un solo comando.

    uv run --with boto3 python deploy.py

Crea: bucket S3, tabla DynamoDB, rol IAM (Bedrock, Textract, Polly), funcion Lambda y su URL publica.
Es seguro volver a correrlo (actualiza lo que ya existe).
"""
import io
import json
import os
import time
import zipfile

import boto3
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION", "us-east-2")
FUNCTION = "studymate"
TABLE = "studymate-data"
ROLE = "studymate-lambda-role"
HERE = os.path.dirname(os.path.abspath(__file__))

session = boto3.Session(region_name=REGION)
sts = session.client("sts")
s3 = session.client("s3")
ddb = session.client("dynamodb")
iam = session.client("iam")
lam = session.client("lambda")

account = sts.get_caller_identity()["Account"]
BUCKET = f"studymate-{account}-{REGION}"
print(f"Cuenta {account} | region {REGION}")


def step(msg):
    print(f"-> {msg}")


# 1) S3 ----------------------------------------------------------------------
step(f"Bucket S3 {BUCKET}")
try:
    s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
except ClientError as e:
    if e.response["Error"]["Code"] not in ("BucketAlreadyOwnedByYou",):
        raise
s3.put_public_access_block(
    Bucket=BUCKET,
    PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True,
        "BlockPublicPolicy": True, "RestrictPublicBuckets": True,
    },
)

# 2) DynamoDB ----------------------------------------------------------------
step(f"Tabla DynamoDB {TABLE}")
try:
    ddb.create_table(
        TableName=TABLE,
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        BillingMode="PAY_PER_REQUEST",
    )
except ClientError as e:
    if e.response["Error"]["Code"] != "ResourceInUseException":
        raise
ddb.get_waiter("table_exists").wait(TableName=TABLE)

# 3) IAM ---------------------------------------------------------------------
step(f"Rol IAM {ROLE}")
trust = {
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}],
}
try:
    role_arn = iam.create_role(RoleName=ROLE, AssumeRolePolicyDocument=json.dumps(trust))["Role"]["Arn"]
    new_role = True
except ClientError as e:
    if e.response["Error"]["Code"] != "EntityAlreadyExists":
        raise
    role_arn = iam.get_role(RoleName=ROLE)["Role"]["Arn"]
    new_role = False

policy = {
    "Version": "2012-10-17",
    "Statement": [
        {"Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
         "Resource": "arn:aws:logs:*:*:*"},
        {"Effect": "Allow", "Action": ["s3:PutObject", "s3:GetObject"], "Resource": f"arn:aws:s3:::{BUCKET}/*"},
        {"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query"],
         "Resource": f"arn:aws:dynamodb:{REGION}:{account}:table/{TABLE}"},
        {"Effect": "Allow", "Action": ["bedrock:InvokeModel", "bedrock:Converse"], "Resource": "*"},
        {"Effect": "Allow", "Action": ["textract:DetectDocumentText"], "Resource": "*"},
        {"Effect": "Allow", "Action": ["polly:SynthesizeSpeech"], "Resource": "*"},
    ],
}
iam.put_role_policy(RoleName=ROLE, PolicyName="studymate-access", PolicyDocument=json.dumps(policy))
if new_role:
    step("Esperando que el rol se propague (15 s)")
    time.sleep(15)

# 4) Lambda ------------------------------------------------------------------
step("Empaquetando y subiendo la funcion Lambda")
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
    for name in ("lambda_function.py", "index.html"):
        z.write(os.path.join(HERE, "app", name), name)
code = buf.getvalue()

env = {"Variables": {"BUCKET": BUCKET, "TABLE": TABLE, "MODEL_ID": "amazon.nova-lite-v1:0", "DAILY_LIMIT": "400"}}
common = dict(Runtime="python3.12", Handler="lambda_function.lambda_handler", Timeout=180,
              MemorySize=512, Environment=env, Role=role_arn)

for attempt in range(8):
    try:
        try:
            lam.get_function(FunctionName=FUNCTION)
            lam.update_function_code(FunctionName=FUNCTION, ZipFile=code)
            lam.get_waiter("function_updated").wait(FunctionName=FUNCTION)
            lam.update_function_configuration(FunctionName=FUNCTION, **common)
        except lam.exceptions.ResourceNotFoundException:
            lam.create_function(FunctionName=FUNCTION, Code={"ZipFile": code}, **common)
        break
    except ClientError as e:
        if "cannot be assumed" in str(e) and attempt < 7:
            time.sleep(5)
            continue
        raise
lam.get_waiter("function_active_v2").wait(FunctionName=FUNCTION)
lam.get_waiter("function_updated_v2").wait(FunctionName=FUNCTION)

# 5) URL publica -------------------------------------------------------------
step("URL publica (Function URL)")
try:
    url = lam.create_function_url_config(FunctionName=FUNCTION, AuthType="NONE")["FunctionUrl"]
except ClientError as e:
    if e.response["Error"]["Code"] != "ResourceConflictException":
        raise
    url = lam.get_function_url_config(FunctionName=FUNCTION)["FunctionUrl"]


def allow(sid, **kw):
    try:
        lam.add_permission(FunctionName=FUNCTION, StatementId=sid, Principal="*", **kw)
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceConflictException":
            raise


allow("url-public-invoke-url", Action="lambda:InvokeFunctionUrl", FunctionUrlAuthType="NONE")
try:
    allow("url-public-invoke", Action="lambda:InvokeFunction", InvokedViaFunctionUrl=True)
except Exception as e:  # boto3 viejo: actualizar con  uv run --with boto3 ...
    print("Aviso (segundo permiso):", e)

print("\nListo! Tu app esta en:\n   ", url)
