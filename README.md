# IDP Invoice Automation using Amazon Bedrock Data Automation

This project implements an Intelligent Document Processing (IDP) solution for invoice automation using AWS Bedrock Data Automation.

The system processes invoices uploaded to an S3 bucket, extracts relevant information using Bedrock Data Automation, and provides annotated results.
It leverages AWS services such as Lambda, S3, SQS, and EventBridge to create a scalable and efficient document processing pipeline.

## Usage Instructions

### Installation

Prerequisites:
- Python 3.12
- AWS CDK CLI
- AWS CLI configured with appropriate credentials
- Docker Desktop (used by CDK to build the Lambda layers)

Steps:
1. Clone the repository
2. Navigate to the project directory
3. Create a virtual environment:
   ```
   python -m venv .venv
   ```
4. Activate the virtual environment:
   - On Windows: `.venv\Scripts\activate.bat`
   - On Unix or MacOS: `source .venv/bin/activate`
5. Install dependencies:
   ```
   pip install -r requirements.txt
   ```
6. synthesize the CloudFormation template for this project.
    ```
    cdk synth
    ```

### Deployment

Before you start:
- **Docker Desktop must be running.** CDK builds the Lambda layers inside the `public.ecr.aws/sam/build-python3.12` image.
- **The first deploy on a machine downloads about 775 MB** (that build image). Use a fast connection; later deploys reuse the cached image.
- **The stack deploys to the AWS CLI's default region** (`app.py` sets no `env`). Check it with `aws configure get region`. The project has been tested in `us-east-2`.
- **Check your AWS identity** with `aws sts get-caller-identity`.

Steps (run from the project folder with the virtual environment activated):

1. **Review `project_config.json`:**

   | Key | Meaning |
   |---|---|
   | `idp_stack_name` | CloudFormation stack name (default `idp-bda`). |
   | `data_automation_profile_id` | Bedrock Data Automation cross-region profile. Use `us.data-automation-v1` for US regions, `eu.data-automation-v1` for EU, `apac.data-automation-v1` for Asia Pacific. |
   | `invoices.blueprint_name` | Name of the BDA blueprint the custom resource creates (or reuses if one with this name already exists). |
   | `invoices.ssm_parameter_name` | SSM parameter that stores the blueprint ARN. |
   | `invoices.max_pages` | Only the first N pages of each PDF are sent to BDA (cost guard). |

2. **Optional: configure email ingestion.** See [Email Ingestion (POC)](#email-ingestion-poc). If you skip this, the email poller runs but does nothing, and you can still upload invoices to S3 directly.

3. **Bootstrap CDK.** Do this once per account and region, and again if the `CDKToolkit` stack has been deleted:
   ```
   cdk bootstrap aws://<ACCOUNT_ID>/<REGION>
   ```
   To check whether it's already done: `aws cloudformation describe-stacks --stack-name CDKToolkit`.

4. **Deploy the stack:**
   ```
   cdk deploy
   ```
   This takes about 10 to 15 minutes, most of it creating the VPC and NAT gateways. The `BlueprintCreateCR` custom resource creates the blueprint and writes its ARN to SSM.

5. **Verify:** upload one file from `sample_invoices/` (see below) and check that the output bucket gets `bda_json/inference_results/...json` and a `bda_bbox_img/...png` within a minute or two. If nothing appears, check the CloudWatch logs of the `process_invoices_bda` and `draw_bboxes_invoices` Lambdas.

### Processing Invoices

1. Upload sample invoice documents from the `sample_invoices` folder to the S3 Input Bucket created by the stack, inside the `invoices/` folder. For example:
   ```
   aws s3 cp sample_invoices/test_invoice_0_1.pdf s3://<INPUT_BUCKET>/invoices/
   ```
   Find the bucket name in the CloudFormation console (stack resources, `InputBucket...`).
2. The system will automatically process the invoices using Bedrock Data Automation.
3. Annotated results and extracted data will be available in the output S3 bucket.

Invoices can also arrive by email; see [Email Ingestion (POC)](#email-ingestion-poc).

### Costs and Tear Down

The stack's VPC runs **two NAT gateways, which cost about $2.30 per day while the stack exists, even when idle**. Bedrock Data Automation is charged per page processed. For demos, deploy shortly before and tear down right after:

```
cdk destroy
```

`cdk destroy` leaves a few things behind, all free or close to it:
- The BDA blueprint and its SSM parameter (the custom resource does not delete them). A redeploy reuses the blueprint.
- The Lambda and VPC flow-log CloudWatch log groups.
- The `CDKToolkit` bootstrap stack and its assets bucket. Keep them if you plan to redeploy.

## Private Files

These files are needed to deploy, but git ignores them. Create them on each computer and keep a backup:

| File | Contents |
|---|---|
| `project_config.local.json` | `{"ebs": {"base_url": "https://<EBS server IP>:8443/ords/kon/ap/v1"}}` |
| `lambda/ebs_invoice_sender/certs/ebs_server.pem` | Certificate of the EBS server |
| `lambda/poll_mailbox/local_credentials.py` | Mailbox login, only needed for email ingestion |

## Email Ingestion (POC)

Besides direct S3 uploads, the stack can pick up invoices from an email inbox. This is a proof of concept.

### How it works

1. **`poll_mailbox` Lambda.** An EventBridge schedule runs it every 2 minutes. It connects to the mailbox over IMAP (SSL) in **read-only** mode: it never marks, moves or deletes emails. It looks at emails from the last `LOOKBACK_DAYS` days whose subject contains `SUBJECT_MARKER`, read or unread, and saves each new one as a raw `.eml` file to the Raw Email Bucket under `emails/<uidvalidity>/<uid>.eml`. Emails already saved are skipped, so each email is processed once. Raw emails expire from the bucket after 30 days.
2. **`extract_attachments` Lambda.** Each new `.eml` triggers it. It extracts every **PDF** attachment (other attachment types are ignored) and uploads it to the Input Bucket as `invoices/<uidvalidity>-<uid>-<nn>-<filename>.pdf`.
3. From there, the normal invoice pipeline described in [Data Flow](#data-flow) processes the PDF.

### Which mailbox it reads

The poller reads the **`INBOX` folder of the mailbox whose login you set in `IMAP_USER`**, on the IMAP server set in `IMAP_HOST` (default `imap.hostinger.com`, port 993). No mailbox is configured in the repository. Until you set real credentials, the poller logs `credentials not configured` and exits without connecting.

Only emails whose **subject contains `KONARIS-IDP-POC`** (not case-sensitive, anywhere in the subject) are processed. All other email in that inbox is never downloaded.

### Where to configure it

The login goes in `lambda/poll_mailbox/local_credentials.py`, which git ignores. Create it if it does not exist:

```python
IMAP_USER = "..."
IMAP_PASSWORD = "..."
```

The other settings are constants at the top of [`lambda/poll_mailbox/index.py`](lambda/poll_mailbox/index.py):

| Setting | Default | Meaning |
|---|---|---|
| `IMAP_USER` (in `local_credentials.py`) | `REPLACE_WITH_IMAP_USER` | Mailbox login, usually the full email address (for example `invoices@yourdomain.com`). |
| `IMAP_PASSWORD` (in `local_credentials.py`) | `REPLACE_WITH_IMAP_PASSWORD` | Mailbox password. |
| `IMAP_HOST` / `IMAP_PORT` | `imap.hostinger.com` / `993` | IMAP server. Change these for another provider (for example `imap.gmail.com`, which needs an app password). |
| `IMAP_MAILBOX` | `INBOX` | Folder to read. |
| `SUBJECT_MARKER` | `KONARIS-IDP-POC` | Text the subject must contain. |
| `LOOKBACK_DAYS` | `2` | How many days back to search. |
| `MAX_MESSAGES_PER_RUN` | `10` | Emails saved per run; the rest are picked up on the next run. |

The 2-minute schedule is set in `idp_stack.py` (`PollMailboxScheduleRule`).

### Steps

1. Create `lambda/poll_mailbox/local_credentials.py` with the mailbox login and password (see above).
2. Deploy, or redeploy if the stack is already up (only the Lambda code changes, which takes about a minute):
   ```
   cdk deploy
   ```
3. Send a test email **to that mailbox** with `KONARIS-IDP-POC` in the subject and an invoice PDF attached (for example one from `sample_invoices/`).
4. Within about 2 minutes, check:
   - The `poll_mailbox` logs show `saved s3://.../emails/...eml`, and a `poll_mailbox summary` line on every run.
   - The `extract_attachments` logs show `Uploaded s3://<INPUT_BUCKET>/invoices/...pdf`.
   - The output bucket gets the results, as for a direct upload.

If the logs say `IMAP login failed`, check the credentials and that IMAP access is enabled for the mailbox.

### Security notes

- **Never commit real credentials.** They belong only in `lambda/poll_mailbox/local_credentials.py`, which git ignores.
- The password is stored in the Lambda's code package, so anyone who can read the function's code in the account can see it. For anything beyond a demo, move the credentials to AWS Secrets Manager.
- The code never logs the password.

## Data Flow
1. **Invoice Upload**:
   - A user uploads an invoice file (PDF or other format) to the **Input S3 Bucket** (`invoices/`).

2. **S3 Event Notification**:
   - This triggers the **`process_input_files` Lambda function**.
   - The Lambda function processes the uploaded file and sends an event message to the **`InvoicesBDA Queue` (SQS)**.

3. **Message Handling**:
   - The SQS queue delivers the message to the **`process_invoices_bda` Lambda function**, which starts the invoice processing workflow.

4. **Invoice Processing Workflow**:
   - The `process_invoices_bda` Lambda performs the following actions:
     - **Stage the PDF**: A copy of the invoice with only its first `max_pages` pages (default 5, set in `project_config.json`) is stored in the **Staging Bucket** under the same key (`invoices/invoice1.pdf`). Pages beyond the limit are never sent to Bedrock Data Automation. The copy carries the object metadata `total-pages`, `pages-processed` and `truncated`. PNG and JPG files are sent as they are.
     - **Retrieve Invoices Blueprint ARN**: It fetches the ARN of the blueprint required for data automation from the **Systems Manager Parameter Store** (`/my-demo/invoices_blueprint`).
     - **Invoke Bedrock Data Automation**: The Lambda function invokes **Amazon Bedrock Data Automation** as an **asynchronous job** to process the invoice.

5. **EventBridge Notification**:
   - Once the Bedrock Data Automation job is completed, it emits an event notification via **Amazon EventBridge**.

6. **Job Completion Rule**:
   - A predefined **Job Completion Rule** in EventBridge triggers the **`draw_bboxes_invoices` Lambda function**.

7. **Annotating Results**:
   - The `draw_bboxes_invoices` Lambda:
     - Annotates the processed invoice with **bounding boxes** (for detected fields or objects) and **confidence scores**.
     - Saves the annotated results to the **Output S3 Bucket** with the following paths:
       - **Extracted Data**: `/bda_json/inference_results/invoices/invoice1.pdf.json` (with the object metadata `total-pages`, `pages-processed` and `truncated`)
       - **Bounding Boxes and Confidence**: `/bda_json/explainability_info_result/invoices/invoice1.pdf.json`
       - **Annotated Images**: `/bda_bbox_img/invoices/invoice1.pdf.page-1.png`, one per processed page
       - For PNG and JPG uploads: `/bda_json/inference_results/invoices/invoice1.png.json` and `/bda_bbox_img/invoices/invoice1.png.png`


## Architecture Diagram

### CDK Custom Resource

The first diagram illustrates the CDK custom resource which triggers a Lambda function to create the BDA blueprint during the initial setup. The Lambda function:
- Checks if a blueprint exists for the document type (e.g., invoices).
- If not, creates the blueprint dynamically for demonstration purposes.
- Stores the created blueprint's ARN in AWS Systems Manager Parameter Store for downstream usage.

![CDK Custom Resource Diagram](architecture_diagrams/IDP_with_BDA_archi_1.png)

### Invoice Processing Pipeline

This architecture automates invoice processing using **Amazon Bedrock Data Automation (BDA)**, integrating AWS services for seamless handling, processing, and annotation of uploaded invoices. It is designed to extract structured data from invoices and store annotated results in a structured format.

![Actual Flow Diagram](architecture_diagrams/IDP_with_BDA_archi_2.png)

The system leverages multiple AWS services to automate the entire invoice processing pipeline. Below is a high-level overview of the architecture:

1. **Input S3 Bucket**: `invoices/`
   - Receives uploaded invoices and triggers processing.

2. **Lambda Functions**:
   - **`process_input_files`**: Handles S3 event notifications and sends data to the SQS queue.
   - **`process_invoices_bda`**: Converts files, invokes Bedrock Data Automation, and manages staging.
   - **`draw_bboxes_invoices`**: Annotates images with bounding boxes and saves results.

3. **Amazon SQS**:
   - Used as a messaging layer between the initial processing Lambda and the Bedrock processing Lambda.

4. **Amazon Bedrock Data Automation**:
   - Performs advanced AI-based data extraction from invoices using blueprints.

5. **EventBridge**:
   - Captures completion events from Bedrock Data Automation and triggers post-processing.

6. **Output S3 Bucket**: `/bda_json/` and `/bda_bbox_img/`
   - Stores extracted data and annotated invoice images for access.

The architecture offers a fully serverless and scalable solution for automating invoice processing using AWS services. It leverages **Amazon Bedrock Data Automation** for advanced AI-based data extraction and annotation, ensuring high accuracy and efficiency. With its modular design, the system handles tasks such as file conversion, blueprint-based data processing, and event-driven workflows seamlessly. It automatically processes uploaded invoices, extracts structured data, and annotates images with bounding boxes and confidence scores, storing results in a structured format within S3 buckets. This approach minimizes manual intervention, provides high reliability, and allows easy integration of additional features or services for enhanced functionality.


## Infrastructure

The project uses AWS CDK to define and deploy the following infrastructure:

- VPC:
  - Public and private subnets
  - S3 VPC Endpoint
- S3 Buckets:
  - Access logs bucket
  - Input bucket
  - Staging bucket
  - Output bucket
  - Raw email bucket (email ingestion POC, objects expire after 30 days)
- Lambda Functions:
  - create_blueprint_cr
  - draw_bboxes_invoices
  - process_input_files
  - process_invoices_bda
  - poll_mailbox (email ingestion POC)
  - extract_attachments (email ingestion POC)
- Lambda Layers:
  - langchain-core-layer
  - pypdfium2-layer
  - pillow-layer
  - boto3-layer
- SQS Queues:
  - InvoicesBDAQueue (with KMS encryption)
  - InvoicesBDADLQ (Dead Letter Queue)
- KMS Key for SQS encryption
- EventBridge rule to trigger downstream lambda
- EventBridge schedule that runs poll_mailbox every 2 minutes
- IAM roles and policies for Lambda functions and other resources

### Baseline performance expectations:
- Invoice processing time: ~30 seconds per page
- End-to-end pipeline execution: <1 minutes per invoice


## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the LICENSE file.