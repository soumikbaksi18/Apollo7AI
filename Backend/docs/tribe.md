The Brain/TRIBEv2 API is live at:
https://188pp6dxt4j5iu-8000.proxy.runpod.net
Interactive API documentation
OpenAPI specification
The API is asynchronous: submit a video, receive a job ID, poll its status, then download the result.
1. Upload a local video
BASE_URL="https://188pp6dxt4j5iu-8000.proxy.runpod.net"

curl --fail-with-body \
  -X POST "$BASE_URL/api/v1/jobs/analyze" \
  -F "video=@/absolute/path/to/video.mp4;type=video/mp4"
Example:
curl --fail-with-body \
  -X POST "https://188pp6dxt4j5iu-8000.proxy.runpod.net/api/v1/jobs/analyze" \
  -F "video=@/Users/jovian/Downloads/sunborn-first-10-seconds-preview.mp4;type=video/mp4"
Expected response:
{
  "job_id": "4245a48c-7c14-4efd-912c-1bc74f45c412",
  "status": "PENDING"
}
2. Submit a public video URL
The URL must be directly downloadable by the RunPod server.
curl --fail-with-body \
  -X POST "$BASE_URL/api/v1/jobs/analyze-url" \
  -H "Content-Type: application/json" \
  -d '{
    "video_url": "https://example.com/video.mp4"
  }'
Expected response:
{
  "job_id": "4245a48c-7c14-4efd-912c-1bc74f45c412",
  "status": "PENDING",
  "filename": "video.mp4"
}
3. Check job status
JOB_ID="4245a48c-7c14-4efd-912c-1bc74f45c412"

curl --fail-with-body \
  "$BASE_URL/api/v1/jobs/$JOB_ID/status"
Example response:
{
  "job_id": "4245a48c-7c14-4efd-912c-1bc74f45c412",
  "status": "STARTED",
  "created_at": "2026-07-26T02:30:00",
  "updated_at": "2026-07-26T02:30:05",
  "error_message": null
}
Possible states are:
PENDING → STARTED → COMPLETED
                  ↘️ FAILED
4. Download the inference result
Call this only after the status becomes COMPLETED:
curl --fail-with-body \
  "$BASE_URL/api/v1/jobs/$JOB_ID/result" \
  --output "tribe_predictions_${JOB_ID}.npz"
The downloaded NumPy archive contains:
preds: predicted brain-activity values
segments: corresponding video segments
Inspect it with:
python -c '
import numpy as np
data = np.load("'"tribe_predictions_${JOB_ID}.npz"'")
print("Arrays:", data.files)
print("preds shape:", data["preds"].shape)
print("segments shape:", data["segments"].shape)
'
Complete upload, poll and download script
This requires jq.
#!/usr/bin/env bash
set -euo pipefail

BASE_URL="https://188pp6dxt4j5iu-8000.proxy.runpod.net"
VIDEO_PATH="/Users/jovian/Downloads/sunborn-first-10-seconds-preview.mp4"

response="$(
  curl --fail-with-body --silent --show-error \
    -X POST "$BASE_URL/api/v1/jobs/analyze" \
    -F "video=@${VIDEO_PATH};type=video/mp4"
)"

job_id="$(printf '%s' "$response" | jq -r '.job_id')"
echo "Job ID: $job_id"

while true; do
  status_response="$(
    curl --fail-with-body --silent --show-error \
      "$BASE_URL/api/v1/jobs/$job_id/status"
  )"

  status="$(printf '%s' "$status_response" | jq -r '.status')"
  echo "Status: $status"

  case "$status" in
    COMPLETED)
      break
      ;;
    FAILED|DELETED)
      printf '%s\n' "$status_response" | jq
      exit 1
      ;;
  esac

  sleep 5
done

output_file="tribe_predictions_${job_id}.npz"

curl --fail-with-body \
  "$BASE_URL/api/v1/jobs/$job_id/result" \
  --output "$output_file"

echo "Result saved to: $output_file"
The endpoint currently has no API-key authentication, so anyone with the URL can submit GPU jobs. Completed and failed job files are automatically cleaned up after approximately six hours.