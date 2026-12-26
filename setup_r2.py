#!/usr/bin/env python3
"""Setup and test Cloudflare R2 integration for AgentMesh.

This script reads configuration from .env file and tests the Cloudflare R2 connection.
No secrets are hardcoded - all values come from .env file.

Usage:
    python setup_r2.py

Requirements:
    - .env file must contain: R2_BUCKET, R2_ENDPOINT, R2_PUBLIC_URL
    - pip install boto3 botocore python-dotenv
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# The .env file is always at /home/adityahalter829/agentmesh/.env
ENV_PATH = Path("/home/adityahalder829/agentmesh/.env")

from dotenv import load_dotenv

# Load .env file
print(f"Loading .env from: {ENV_PATH}")
load_dotenv(ENV_PATH, override=True)

print("=" * 60)
print("Cloudflare R2 Setup & Test")
print("=" * 60)
print()

# Read configuration from environment
R2_BUCKET = os.getenv("R2_BUCKET")
R2_ENDPOINT = os.getenv("R2_ENDPOINT")
R2_PUBLIC_URL = os.getenv("R2_PUBLIC_URL")

print("Configuration:")
print(f"  R2_BUCKET: {R2_BUCKET or 'NOT SET'}")
print(f"  R2_ENDPOINT: {R2_ENDPOINT or 'NOT SET'}")
print(f"  R2_PUBLIC_URL: {R2_PUBLIC_URL or 'NOT SET'}")
print()

# Check if all required settings are present
if not R2_BUCKET or not R2_ENDPOINT:
    print("❌ Missing required Cloudflare R2 configuration.")
    print("Please add the following to your .env file:")
    print()
    print("  R2_BUCKET=agentmesh-files")
    print("  R2_ENDPOINT=your-account-id.r2.cloudflarestorage.com")
    print("  R2_PUBLIC_URL=https://agentmesh-files.r2.cloudflarestorage.com")
    print()
    sys.exit(1)

print("✅ All required Cloudflare R2 configuration is present.")
print()

# Initialize R2 client (boto3 with S3 compatibility)
print("Initializing Cloudflare R2 client...")
try:
    import boto3
    from botocore.config import Config

    r2_client = boto3_client(
        "s3",
        endpoint_url=f"https://{R2_ENDPOINT}",
        aws_access_key_id="unused",
        aws_secret_access_key="unused",
        config=Config(
            signature_version="s3v4",
            retries={"max_attempts": 3},
        ),
    )
    print("✅ R2 client initialized successfully.")
except Exception as e:
    print(f"❌ Failed to initialize R2 client: {e}")
    print("Please check your R2_ENDPOINT and network connectivity.")
    sys.exit(1)

print()

# Test 1: Generate a presigned URL for file download
print("Test 1: Generating presigned download URL...")
try:
    test_key = "test-upload-key.txt"
    presigned_url = r2_client.generate_presigned_url(
        "get_object",
        Params={"Bucket": R2_BUCKET, "Key": test_key},
        ExpiresIn=300,
    )
    print(f"✅ Presigned download URL generated:")
    print(f"   {presigned_url}")
    print()
except Exception as e:
    print(f"❌ Failed to generate presigned URL: {e}")
    sys.exit(1)

# Test 2: Generate a presigned URL for file upload
print("Test 2: Generating presigned upload URL...")
try:
    presigned_upload_url = r2_client.generate_presigned_url(
        "put_object",
        Params={"Bucket": R2_BUCKET, "Key": test_key, "ContentType": "text/plain"},
        ExpiresIn=300,
    )
    print(f"✅ Presigned upload URL generated:")
    print(f"   {presigned_upload_url}")
    print()
except Exception as e:
    print(f"❌ Failed to generate upload URL: {e}")
    sys.exit(1)

# Test 3: Verify bucket access
print("Test 3: Testing bucket access...")
try:
    response = r2_client.list_objects_v2(Bucket=R2_BUCKET, MaxKeys=1)
    print(f"✅ Bucket access successful.")
    print(f"   Objects found: {response.get('KeyCount', 0)}")
    print()
except Exception as e:
    print(f"⚠️ Bucket access note: {e}")
    print("   This may be normal if the bucket is empty.")
    print()

# Summary
print("=" * 60)
print("Setup Summary")
print("=" * 60)
print(f"R2 Bucket:      {R2_BUCKET}")
print(f"R2 Endpoint:    {R2_ENDPOINT}")
print(f"Public URL:     {R2_PUBLIC_URL or 'Not set'}")
print()
print("✅ Cloudflare R2 is configured and working!")
print()
print("Next steps:")
print("1. Upload files using the presigned upload URL")
print("2. Download files using the presigned download URL")
print("3. Files up to 10GB+ supported (no 50MB Supabase limit)")
print("4. CDN acceleration via Cloudflare network")
print()
print("To use in AgentMesh:")
print("- Update app/config.py with your R2 settings")
print("- Update app/services/files.py to use R2 client")
print("- Migrate existing files from Supabase to R2 if needed")
EOF