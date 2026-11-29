#!/usr/bin/env python3
"""
Automated end-to-end verification server for Approval Mode.
Tests:
1. Approve single command -> receives EXECUTE_CODE_RESULT with output
2. Reject single command -> receives COMMAND_REJECTED
3. Approve all -> executes step 3 AND auto-executes step 4 without user clicking
"""

import asyncio
import json
import uvicorn
from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

test_results = {
    "test1_approve": False,
    "test2_reject": False,
    "test3_approve_all": False,
    "test3b_auto_step4": False,
}

@app.get("/settings")
def get_settings():
    return {"auto_approve": False}

@app.get("/keys")
def get_keys():
    return []

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    print("[Server] WebSocket connected from Electron renderer.")

    req_id = "req-test-101"

    try:
        # Initial greeting / startup info
        await asyncio.sleep(0.5)

        # -------------------------------------------------------------------
        # TEST 1: APPROVE
        # -------------------------------------------------------------------
        print("\n--- STARTING TEST 1: APPROVE COMMAND ---")
        await ws.send_text(json.dumps({
            "type": "STEP_EXECUTION_REQUEST",
            "request_id": req_id,
            "step_id": "step_1",
            "data": {
                "instructions": "Step 1: Check echo output",
                "code": "echo APPROVED_SUCCESS_XYZ"
            }
        }))

        msg1_raw = await ws.receive_text()
        print(f"[Server] Received for Test 1: {msg1_raw}")
        msg1 = json.loads(msg1_raw)
        assert msg1.get("type") == "EXECUTE_CODE_RESULT", f"Unexpected type: {msg1.get('type')}"
        assert msg1.get("success") is True, "Success should be True"
        assert "APPROVED_SUCCESS_XYZ" in msg1.get("output", ""), "Expected output not found"
        test_results["test1_approve"] = True
        print("✓ TEST 1 PASSED: Approve executed and returned valid result!")

        await asyncio.sleep(0.5)

        # -------------------------------------------------------------------
        # TEST 2: REJECT
        # -------------------------------------------------------------------
        print("\n--- STARTING TEST 2: REJECT COMMAND ---")
        await ws.send_text(json.dumps({
            "type": "STEP_EXECUTION_REQUEST",
            "request_id": req_id,
            "step_id": "step_2",
            "data": {
                "instructions": "Step 2: Dangerous command to reject",
                "code": "echo DANGEROUS_REJECT_ME"
            }
        }))

        msg2_raw = await ws.receive_text()
        print(f"[Server] Received for Test 2: {msg2_raw}")
        msg2 = json.loads(msg2_raw)
        assert msg2.get("type") == "COMMAND_REJECTED", f"Unexpected type: {msg2.get('type')}"
        assert msg2.get("success") is False, "Success should be False for rejection"
        test_results["test2_reject"] = True
        print("✓ TEST 2 PASSED: Reject correctly returned COMMAND_REJECTED!")

        await asyncio.sleep(0.5)

        # -------------------------------------------------------------------
        # TEST 3: APPROVE ALL
        # -------------------------------------------------------------------
        print("\n--- STARTING TEST 3: APPROVE ALL & AUTO-RUN ---")
        await ws.send_text(json.dumps({
            "type": "STEP_EXECUTION_REQUEST",
            "request_id": req_id,
            "step_id": "step_3",
            "data": {
                "instructions": "Step 3: Click Approve all",
                "code": "echo APPROVE_ALL_TRIGGER_3"
            }
        }))

        msg3_raw = await ws.receive_text()
        print(f"[Server] Received for Test 3 (Step 3): {msg3_raw}")
        msg3 = json.loads(msg3_raw)
        assert msg3.get("type") == "EXECUTE_CODE_RESULT"
        assert "APPROVE_ALL_TRIGGER_3" in msg3.get("output", "")
        test_results["test3_approve_all"] = True
        print("✓ TEST 3 (Step 3) PASSED: Approve all executed step 3!")

        # Step 4 should now auto-run without clicking!
        print("\n--- SENDING STEP 4 (Should auto-run without any button click) ---")
        await ws.send_text(json.dumps({
            "type": "STEP_EXECUTION_REQUEST",
            "request_id": req_id,
            "step_id": "step_4",
            "data": {
                "instructions": "Step 4: Should auto-run",
                "code": "echo STEP_4_AUTORUN_CONFIRMED"
            }
        }))

        msg4_raw = await ws.receive_text()
        print(f"[Server] Received for Test 3 (Step 4 auto-run): {msg4_raw}")
        msg4 = json.loads(msg4_raw)
        assert msg4.get("type") == "EXECUTE_CODE_RESULT"
        assert "STEP_4_AUTORUN_CONFIRMED" in msg4.get("output", "")
        test_results["test3b_auto_step4"] = True
        print("✓ TEST 3 (Step 4) PASSED: Step 4 auto-executed seamlessly!")

        print("\n" + "=" * 50)
        print("ALL 3 APPROVAL MODE TESTS COMPLETED SUCCESSFULLY!")
        print("=" * 50 + "\n")

    except Exception as e:
        print(f"\n❌ TEST FAILED WITH ERROR: {e}")
    finally:
        await ws.close()

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8008)
