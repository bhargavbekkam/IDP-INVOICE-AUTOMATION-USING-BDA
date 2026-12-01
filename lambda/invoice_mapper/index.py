## Runs when a BDA result is saved in the output bucket: maps it, saves the EBS JSON and calls the EBS sender.
##   ebs_json/payload/<key>  what is sent to EBS
##   ebs_json/review/<key>   why an invoice was not sent
##   ebs_json/result/<key>   what EBS answered
import hashlib
import json
import os
from decimal import Decimal
from urllib.parse import unquote_plus

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from mapper import ReviewRequired, map_invoice

RESULT_PREFIX = "bda_json/inference_results/"
# final answers; every other outcome ends in the failure queue
FINAL_OUTCOMES = ("SUCCESS", "ALREADY_RECEIVED", "DUPLICATE", "VALIDATION_ERROR", "INVALID_INPUT")
# the sender may take 2 minutes, and a lost connection must not call it a second time
SENDER_CONFIG = Config(read_timeout=150, connect_timeout=5, retries={"total_max_attempts": 1})


def read_json(s3, bucket, key):
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as e:
        if e.response["Error"]["Code"] == "NoSuchKey":
            return None
        raise
    return json.loads(body)


def save_json(s3, bucket, key, value):
    s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(value, indent=2).encode("utf-8"),
                  ContentType="application/json")


def send(lambda_client, invoice):
    response = lambda_client.invoke(FunctionName=os.environ["SENDER_FUNCTION_NAME"],
                                    InvocationType="RequestResponse", Payload=json.dumps(invoice).encode("utf-8"))
    if response.get("FunctionError"):
        raise RuntimeError("EBS sender failed, see its log")
    return json.loads(response["Payload"].read())


def process(bucket, key, s3, lambda_client):
    if not key.startswith(RESULT_PREFIX) or not key.endswith(".json"):
        return {"outcome": "IGNORED"}
    document_key = key[len(RESULT_PREFIX):-len(".json")]

    result_object = s3.get_object(Bucket=bucket, Key=key)
    inference = json.loads(result_object["Body"].read(), parse_float=Decimal)
    truncated = result_object.get("Metadata", {}).get("truncated") == "true"

    # the same file always gets the same reference, so EBS refuses to stage it twice
    document = s3.get_object(Bucket=os.environ["INPUT_BUCKET"], Key=document_key)["Body"].read()
    external_ref = "BDA-" + hashlib.sha256(document).hexdigest()
    summary = {"kon_external_ref": external_ref}

    previous = read_json(s3, bucket, f"ebs_json/result/{document_key}.json") or {}
    if previous.get("kon_external_ref") == external_ref and previous.get("outcome") == "SUCCESS":
        return {**summary, "outcome": "ALREADY_SENT"}

    try:
        invoice = map_invoice(inference, external_ref, json.loads(os.environ["EBS_DEFAULTS"]), truncated)
    except ReviewRequired as e:
        save_json(s3, bucket, f"ebs_json/review/{document_key}.json",
                  {**summary, "outcome": "REVIEW_REQUIRED", "reasons": e.reasons})
        return {**summary, "outcome": "REVIEW_REQUIRED", "reasons": e.reasons}

    save_json(s3, bucket, f"ebs_json/payload/{document_key}.json", invoice)
    if os.environ.get("SEND_TO_EBS") != "true":
        return {**summary, "outcome": "NOT_SENT"}

    result = send(lambda_client, invoice)
    save_json(s3, bucket, f"ebs_json/result/{document_key}.json", result)
    return {**summary, **{k: result.get(k) for k in ("outcome", "http_status", "kon_invoice_id", "error_id")}}


def lambda_handler(event, context):
    s3 = boto3.client("s3")
    lambda_client = boto3.client("lambda", config=SENDER_CONFIG)
    for record in event["Records"]:
        key = unquote_plus(record["s3"]["object"]["key"])
        summary = process(record["s3"]["bucket"]["name"], key, s3, lambda_client)
        print(json.dumps(summary))  # never log the invoice itself
        if summary["outcome"] not in (*FINAL_OUTCOMES, "IGNORED", "ALREADY_SENT", "REVIEW_REQUIRED", "NOT_SENT"):
            raise RuntimeError(f"Invoice not confirmed by EBS: {summary['outcome']}")
