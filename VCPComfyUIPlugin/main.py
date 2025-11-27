import os
import json
import sys
import time
import glob
import uuid
import threading
import base64
import re

# requests library will be needed for HTTP calls
try:
    import requests
except ImportError:
    pass  # Handled inside functions

# --- Setup: Load .env file and Prepare Paths ---
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))

def load_env_file(filepath):
    """Loads a .env file into the environment variables."""
    if not os.path.isfile(filepath):
        return
    with open(filepath) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                key = key.strip()
                value = value.strip()
                if key not in os.environ:
                    os.environ[key] = value

# Load config.env from the plugin directory
env_path = os.path.join(PLUGIN_DIR, 'config.env')
load_env_file(env_path)

# --- Configuration from Environment Variables ---
COMFYUI_BASE_URL = os.getenv("COMFYUI_BASE_URL", "http://127.0.0.1:8001").rstrip('/')
COMFYUI_WORKFLOWS_PATH_REL = os.getenv("COMFYUI_WORKFLOWS_PATH", "workflows")
COMFYUI_OUTPUT_IMAGE_TYPE = os.getenv("COMFYUI_OUTPUT_IMAGE_TYPE", "url").lower()
COMFYUI_REQUEST_TIMEOUT_SECONDS = int(os.getenv("COMFYUI_REQUEST_TIMEOUT_SECONDS", "120"))
CALLBACK_BASE_URL = os.getenv("CALLBACK_BASE_URL", "")
PLUGIN_NAME_FOR_CALLBACK = os.getenv("PLUGIN_NAME_FOR_CALLBACK", "VCPComfyUIPlugin")

# Resolve absolute path for workflows
COMFYUI_WORKFLOWS_PATH_ABS = os.path.join(PLUGIN_DIR, COMFYUI_WORKFLOWS_PATH_REL)

# --- Logging ---
log_file_path = os.path.join(PLUGIN_DIR, "debug_log.txt")

def log_event(level, message):
    """Logs events to both stderr (for VCP logs) and a local file."""
    timestamp = time.strftime('%Y-%m-%d %H:%M:%S')
    log_msg = f"[{timestamp}] [{level.upper()}] {message}"
    print(f"[VCPComfyUIPlugin] {log_msg}", file=sys.stderr)
    sys.stderr.flush()
    try:
        with open(log_file_path, "a", encoding="utf-8") as f:
            f.write(log_msg + "\n")
    except:
        pass

# --- Helper Functions ---

def normalize_params(params):
    """
    Normalizes parameter keys to handle case-insensitivity and synonyms.
    Returns a new dictionary with normalized keys, preserving original values.
    """
    normalized = {}
    synonyms = {
        "prompt": ["prompt", "caption", "text", "positive_prompt"],
        "negative_prompt": ["negative_prompt", "negative"],
        "width": ["width", "w"],
        "height": ["height", "h"],
        "steps": ["steps", "step_count"],
        "cfg": ["cfg", "cfg_scale"],
        "seed": ["seed", "random_seed"],
        "model_name": ["model_name", "checkpoint", "ckpt_name"],
        "workflow_id": ["workflow_id", "template"],
        "workflow_json": ["workflow_json", "workflow_data"]
    }

    # First copy all original params
    normalized.update(params)

    # Create a lower-case map of the current params for easier lookup
    lower_case_params = {k.lower(): v for k, v in params.items()}

    # Check for known keys and their synonyms
    for standard_key, synonym_list in synonyms.items():
        if standard_key not in normalized:
            for syn in synonym_list:
                if syn in params:
                    normalized[standard_key] = params[syn]
                    break
                elif syn.lower() in lower_case_params:
                    normalized[standard_key] = lower_case_params[syn.lower()]
                    break

    return normalized

def upload_image_to_comfyui(image_data_base64, filename_prefix="vcp_upload"):
    """
    Uploads a base64 encoded image to ComfyUI.
    Returns the node input dictionary expected by LoadImage nodes.
    """
    import requests

    # Handle Data URI scheme if present
    if ',' in image_data_base64:
        header, encoded = image_data_base64.split(',', 1)
    else:
        encoded = image_data_base64

    try:
        image_bytes = base64.b64decode(encoded)
    except Exception as e:
        raise ValueError(f"Failed to decode base64 image data: {str(e)}")

    # Generate a unique filename
    filename = f"{filename_prefix}_{uuid.uuid4().hex}.png"

    files = {
        'image': (filename, image_bytes, 'image/png'),
        'overwrite': (None, 'true')
    }

    try:
        upload_url = f"{COMFYUI_BASE_URL}/upload/image"
        log_event("info", f"Uploading image to {upload_url}")
        response = requests.post(upload_url, files=files, timeout=30)
        response.raise_for_status()

        # ComfyUI returns: {"name": "filename.png", "subfolder": "", "type": "input"}
        result = response.json()
        log_event("info", f"Image uploaded successfully: {result}")
        return result
    except Exception as e:
        log_event("error", f"Failed to upload image to ComfyUI: {str(e)}")
        raise

def handle_hyper_stack_trace(params):
    """
    Scans parameters for 'file://' URLs.
    If found:
      1. Checks if file exists locally.
      2. If not, checks if a corresponding base64 param exists (retry mechanism).
      3. If neither, raises the FILE_NOT_FOUND_LOCALLY error.
      4. If base64 exists, uploads to ComfyUI and updates params.
    """
    import requests # Ensure imported

    # Create a copy of keys to iterate safely while modifying dictionary
    keys = list(params.keys())

    for key in keys:
        value = params[key]
        if isinstance(value, str) and value.startswith("file://"):
            from urllib.parse import urlparse
            from urllib.request import url2pathname

            p = urlparse(value)
            file_path = url2pathname(p.path)

            # Check if local file exists
            if os.path.exists(file_path):
                # If it exists locally, we might need to upload it anyway if ComfyUI is remote,
                # or if we are just using the upload mechanism to standardize.
                # For this plugin, let's assume we upload everything to ComfyUI to be safe.
                try:
                    with open(file_path, "rb") as f:
                        image_bytes = f.read()
                        b64_data = base64.b64encode(image_bytes).decode('utf-8')
                        comfy_node_input = upload_image_to_comfyui(b64_data)
                        params[key] = comfy_node_input # Replace URL with Comfy object
                except Exception as e:
                     log_event("error", f"Error reading local file {file_path}: {e}")
                     # Fall through to error

            # Check for base64 replacement (VCP Server retry logic)
            # The server replaces the failed parameter (e.g., 'image_url')
            # with 'image_base64' (or 'image_base64_1' if batch?).
            # Wait, the manual says: "removes image_url_1 and adds image_base64_1".
            # So if we are here, it means the key is STILL a file:// URL.
            # This implies it's the FIRST attempt or the file really is missing.

            # However, we must check if we missed the replacement because of name mismatch?
            # No, logic is:
            # 1. Plugin receives { img: "file://..." }
            # 2. Plugin fails with FILE_NOT_FOUND_LOCALLY for "img"
            # 3. Server fetches file, calls Plugin with { img_base64: "data:..." } (removing "img")

            # So if we see "file://", it implies we haven't received the base64 version yet (or it's a local file).

            if not os.path.exists(file_path):
                # Throw the special error
                error_payload = {
                    "status": "error",
                    "code": "FILE_NOT_FOUND_LOCALLY",
                    "error": f"File not found locally: {value}",
                    "fileUrl": value,
                    "failedParameter": key
                }
                # We must print this to stdout and exit.
                # We raise a specialized exception to be caught in main.
                raise FileNotFoundError(json.dumps(error_payload))

    # Now check if there are any `*_base64` params that need uploading
    # This happens when the server HAS done the replacement.
    keys = list(params.keys())
    for key in keys:
        if key.endswith("_base64") or key == "image_base64":
            base64_data = params[key]
            if isinstance(base64_data, str) and len(base64_data) > 100: # Simple check
                log_event("info", f"Found base64 data in '{key}', uploading to ComfyUI...")
                try:
                    comfy_input = upload_image_to_comfyui(base64_data)

                    # We need to map this back to a parameter ComfyUI workflow expects.
                    # Usually the workflow expects a filename or the input object.
                    # If the original param was 'image_url', now we have 'image_base64'.
                    # We should probably store this 'comfy_input' in a way that 'modify_workflow_params' can use.
                    # For simplicty, let's update the param in place AND try to map it to 'image' or similar.
                    params[key] = comfy_input

                    # If this was 'image_base64', maybe the user meant 'image' input for a node?
                    # We'll leave it in params; modify_workflow_params needs to look for it.

                except Exception as e:
                     log_event("error", f"Failed to handle base64 param {key}: {e}")

# --- Command Handlers ---

def handle_list_workflows(params):
    try:
        if not os.path.isdir(COMFYUI_WORKFLOWS_PATH_ABS):
            return {"status": "error", "error": f"Workflows directory not found: {COMFYUI_WORKFLOWS_PATH_ABS}"}

        workflow_files = []
        for filepath in glob.glob(os.path.join(COMFYUI_WORKFLOWS_PATH_ABS, '*.json')):
            workflow_files.append(os.path.basename(filepath))

        return {"status": "success", "result": json.dumps(workflow_files)}
    except Exception as e:
        log_event("error", f"Error in handle_list_workflows: {str(e)}")
        return {"status": "error", "error": f"Failed to list workflows: {str(e)}"}

def handle_discover_environment(params):
    try:
        import requests
        environment_data = {}
        object_info_url = f"{COMFYUI_BASE_URL}/object_info"

        log_event("info", f"Fetching object_info from: {object_info_url}")
        response = requests.get(object_info_url, timeout=45)
        response.raise_for_status()
        full_object_info = response.json()
        environment_data["available_nodes"] = list(full_object_info.keys())

        # Helper to extract lists from object_info
        def extract_list(node_names, input_name):
            extracted = []
            for name in node_names:
                if name in full_object_info:
                    inputs = full_object_info[name].get("input", {}).get("required", {})
                    param = inputs.get(input_name)
                    if isinstance(param, list) and len(param) > 0 and isinstance(param[0], list):
                        extracted.extend(param[0])
            return extracted

        environment_data["checkpoints"] = list(set(extract_list(
            ["CheckpointLoaderSimple", "CheckpointLoader", "UltimateSDUpscale", "Efficient Loader"], "ckpt_name")))

        environment_data["samplers"] = list(set(extract_list(["KSampler"], "sampler_name")))
        environment_data["schedulers"] = list(set(extract_list(["KSampler"], "scheduler")))
        environment_data["loras"] = list(set(extract_list(["LoraLoader"], "lora_name")))
        environment_data["vaes"] = list(set(extract_list(["VAELoader"], "vae_name")))

        # Fallbacks (simplified from original for brevity)
        endpoints = {
            "samplers": "samplers", "schedulers": "schedulers",
            "loras": "loras", "vaes": "vae", "controlnets": "controlnets"
        }
        for key, ep in endpoints.items():
            if not environment_data.get(key):
                try:
                    r = requests.get(f"{COMFYUI_BASE_URL}/{ep}", timeout=5)
                    if r.status_code == 200: environment_data[key] = r.json()
                except: pass

        return {"status": "success", "result": json.dumps(environment_data)}

    except Exception as e:
        log_event("error", f"Discovery failed: {e}")
        return {"status": "error", "error": str(e)}

def handle_describe_node(params):
    try:
        import requests
        node_class_type = params.get("node_class_type")
        if not node_class_type:
            return {"status": "error", "error": "Missing 'node_class_type'."}

        response = requests.get(f"{COMFYUI_BASE_URL}/object_info", timeout=45)
        response.raise_for_status()
        full_object_info = response.json()

        if node_class_type not in full_object_info:
            return {"status": "error", "error": f"Node '{node_class_type}' not found."}

        node_info = full_object_info[node_class_type]
        result = {
            "class_type": node_class_type,
            "display_name": node_info.get("display_name", node_class_type),
            "category": node_info.get("category", "unknown"),
            "inputs": [],
            "outputs": []
        }

        # Simplified input processing
        for group in ["required", "optional"]:
             for name, config in node_info.get("input", {}).get(group, {}).items():
                t = config[0] if isinstance(config, list) else "UNKNOWN"
                is_combo = isinstance(t, list)
                result["inputs"].append({
                    "name": name,
                    "required": group == "required",
                    "type": "COMBO" if is_combo else t,
                    "options": t if is_combo else None
                })

        return {"status": "success", "result": json.dumps(result, indent=2)}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_generate_workflow(params):
    # (Kept mostly similar to original, just condensed logging)
    ai_workflow_description_str = params.get("ai_workflow_description")
    if not ai_workflow_description_str:
        return {"status": "error", "error": "Missing 'ai_workflow_description'."}
    try:
        data = json.loads(ai_workflow_description_str) if isinstance(ai_workflow_description_str, str) else ai_workflow_description_str
        comfy_workflow = {}
        ai_to_comfy_id_map = {}
        next_id = 1

        for node in data.get("nodes", []):
            ai_id = node.get("ai_node_id")
            comfy_id = str(next_id)
            ai_to_comfy_id_map[ai_id] = comfy_id
            next_id += 1

            comfy_node = {
                "inputs": {},
                "class_type": node.get("class_type"),
                "_meta": {"title": node.get("display_name", node.get("class_type"))}
            }

            for k, v in node.get("inputs", {}).items():
                if isinstance(v, list) and len(v) == 2 and isinstance(v[1], int):
                    comfy_node["inputs"][k] = [ai_to_comfy_id_map.get(v[0]), v[1]]
                else:
                    comfy_node["inputs"][k] = v
            comfy_workflow[comfy_id] = comfy_node

        return {"status": "success", "result": json.dumps(comfy_workflow)}
    except Exception as e:
        log_event("error", f"Workflow generation error: {e}")
        return {"status": "error", "error": str(e)}

def modify_workflow_params(workflow_data, ai_params):
    # Enhanced to handle uploaded images and normalized params

    # 1. Identify key nodes
    prompt_node_id = None
    negative_prompt_node_id = None
    ksampler_node_id = None
    checkpoint_node_id = None
    load_image_node_id = None # New: for img2img

    for node_id, node_info in workflow_data.items():
        class_type = node_info.get("class_type") or node_info.get("type")
        meta = node_info.get("_meta", {}).get("title", "").lower()

        if class_type == "CLIPTextEncode":
            if "negative" in meta or ("widgets_values" in node_info and "negative" in str(node_info["widgets_values"]).lower()):
                negative_prompt_node_id = node_id
            elif not prompt_node_id:
                prompt_node_id = node_id
        elif class_type == "KSampler":
            ksampler_node_id = node_id
        elif class_type in ["CheckpointLoader", "CheckpointLoaderSimple", "Efficient Loader", "UltimateSDUpscale"]:
            checkpoint_node_id = node_id
        elif class_type == "LoadImage":
             if not load_image_node_id: load_image_node_id = node_id

    # 2. Apply params
    def set_input(nid, field, val):
        if nid and workflow_data.get(nid):
            if "inputs" not in workflow_data[nid]: workflow_data[nid]["inputs"] = {}
            workflow_data[nid]["inputs"][field] = val
            log_event("info", f"Set node {nid} input '{field}' to '{val}'")

    set_input(prompt_node_id, "text", ai_params.get("prompt"))
    set_input(negative_prompt_node_id, "text", ai_params.get("negative_prompt"))
    set_input(checkpoint_node_id, "ckpt_name", ai_params.get("model_name"))

    # Handle Image Uploads for LoadImage
    # If we have an uploaded image param (which is a dict from upload_image_to_comfyui)
    # We look for any param that looks like a ComfyUI image object
    for k, v in ai_params.items():
        if isinstance(v, dict) and "name" in v and "subfolder" in v and "type" in v:
            # This looks like an uploaded image. Assign to LoadImage node if it exists.
            if load_image_node_id:
                set_input(load_image_node_id, "image", v.get("name"))
                # Note: LoadImage usually just takes the filename string in 'image' input
                # or upload widget.
                log_event("info", f"Assigned uploaded image {v.get('name')} to LoadImage node {load_image_node_id}")

    if ksampler_node_id:
        for p in ["seed", "steps", "cfg", "sampler_name", "scheduler", "denoise"]:
            if ai_params.get(p) is not None:
                set_input(ksampler_node_id, p, ai_params.get(p))

    # Custom Params
    if "custom_params" in ai_params:
        try:
            cp = ai_params["custom_params"]
            if isinstance(cp, str): cp = json.loads(cp)
            if isinstance(cp, dict):
                for nid, inputs in cp.items():
                    if nid in workflow_data:
                        for k, v in inputs.items():
                            set_input(nid, k, v)
        except Exception as e:
            log_event("error", f"Custom params error: {e}")

    return workflow_data

# --- Asynchronous Monitor ---

def monitor_task(prompt_id, callback_url, image_type="url"):
    """
    Background thread function.
    Polls ComfyUI for status. When done, sends callback.
    """
    import requests

    log_event("info", f"Starting monitor for prompt_id: {prompt_id}")

    try:
        # Polling loop
        while True:
            time.sleep(2)
            try:
                history_resp = requests.get(f"{COMFYUI_BASE_URL}/history/{prompt_id}", timeout=10)
                if history_resp.status_code == 200:
                    history_data = history_resp.json()
                    if prompt_id in history_data:
                        log_event("info", f"Task {prompt_id} completed. Processing results.")

                        # Process results
                        outputs = history_data[prompt_id].get("outputs", {})
                        image_outputs_list = []

                        for node_id, node_output in outputs.items():
                            if "images" in node_output:
                                for img in node_output["images"]:
                                    fname = img.get("filename")
                                    subfolder = img.get("subfolder", "")
                                    itype = img.get("type", "output")

                                    img_url = f"{COMFYUI_BASE_URL}/view?filename={fname}&subfolder={subfolder}&type={itype}"

                                    img_data = {"filename": fname, "type": "url", "data": img_url}

                                    if image_type == "base64":
                                        try:
                                            r = requests.get(img_url, timeout=30)
                                            if r.status_code == 200:
                                                b64 = base64.b64encode(r.content).decode('utf-8')
                                                img_data["type"] = "base64"
                                                img_data["data"] = b64
                                        except Exception as e:
                                            log_event("warn", f"Failed to fetch base64 for {fname}: {e}")

                                    image_outputs_list.append(img_data)

                        # Construct Callback Payload
                        # VCP expects a JSON result.
                        result_payload = {
                            "image_outputs": image_outputs_list,
                            "prompt_id": prompt_id
                        }

                        callback_payload = {
                            "requestId": prompt_id, # Using prompt_id as request ID
                            "status": "Succeed",
                            "result": json.dumps(result_payload)
                        }

                        # Send Callback
                        full_callback_url = f"{CALLBACK_BASE_URL}/{PLUGIN_NAME_FOR_CALLBACK}/{prompt_id}"
                        log_event("info", f"Sending callback to {full_callback_url}")

                        cb_resp = requests.post(full_callback_url, json=callback_payload, timeout=30)
                        log_event("info", f"Callback response: {cb_resp.status_code}")
                        break # Exit loop

            except Exception as e:
                log_event("warn", f"Polling error: {e}")
                # Don't break, keep trying? Or verify if job failed?
                # For now, simplistic infinite loop until success or process kill.
    except Exception as e:
        log_event("error", f"Monitor thread crashed: {e}")

def handle_generate_image_async(params):
    import requests

    # 1. Load Workflow
    workflow_data = None
    if params.get("workflow_json"):
        try:
            wf_json = params["workflow_json"]
            if isinstance(wf_json, str):
                # Clean up markers
                wf_json = wf_json.replace("「始」", "").replace("「末」", "")
                workflow_data = json.loads(wf_json)
            else:
                workflow_data = wf_json
        except Exception as e:
            return {"status": "error", "error": f"Invalid workflow_json: {e}"}

    elif params.get("workflow_id"):
        path = os.path.join(COMFYUI_WORKFLOWS_PATH_ABS, params["workflow_id"])
        if os.path.exists(path):
            with open(path, 'r') as f: workflow_data = json.load(f)
        else:
            return {"status": "error", "error": "Workflow file not found."}
    else:
        return {"status": "error", "error": "Missing workflow_id or workflow_json."}

    # Normalize UI format ({"nodes": [...]}) to API format ({ "id": node, ... })
    if workflow_data and "nodes" in workflow_data and isinstance(workflow_data["nodes"], list):
            workflow_data = {str(n["id"]): n for n in workflow_data["nodes"]}

    # 2. Modify Workflow
    client_id = str(uuid.uuid4())
    workflow_data = modify_workflow_params(workflow_data, params)

    # 3. Submit to ComfyUI
    try:
        payload = {"prompt": workflow_data, "client_id": client_id}
        resp = requests.post(f"{COMFYUI_BASE_URL}/prompt", json=payload, timeout=30)
        resp.raise_for_status()
        prompt_id = resp.json().get("prompt_id")
        if not prompt_id: raise ValueError("No prompt_id returned")
    except Exception as e:
        return {"status": "error", "error": f"ComfyUI submission failed: {e}"}

    # 4. Start Background Monitor
    if CALLBACK_BASE_URL:
        t = threading.Thread(target=monitor_task, args=(prompt_id, CALLBACK_BASE_URL, COMFYUI_OUTPUT_IMAGE_TYPE))
        t.start()
        log_event("info", f"Background thread started for {prompt_id}")
    else:
        log_event("warn", "CALLBACK_BASE_URL not set. Async callback will fail.")

    # 5. Return Placeholder
    placeholder = f"{{{{VCP_ASYNC_RESULT::VCPComfyUIPlugin::{prompt_id}}}}}"
    msg = f"Image generation started (ID: {prompt_id}).\nPlaceholder: {placeholder}"

    return {"status": "success", "result": placeholder}


# --- Main Execution ---

def main():
    try:
        raw_input = sys.stdin.read()
        if not raw_input:
            print(json.dumps({"status": "error", "error": "No input"}))
            return

        request = json.loads(raw_input)

        # Batch Processing Support
        # Check for command1, command2... or just command
        commands = []
        if "command" in request:
            commands.append(request)
        else:
            # Look for commandN
            i = 1
            while f"command{i}" in request:
                cmd_key = f"command{i}"
                # Construct sub-request params by looking for suffixes
                sub_req = {"command": request[cmd_key]}
                suffix = str(i)
                for k, v in request.items():
                    if k.endswith(suffix) and k != cmd_key:
                        # e.g. prompt1 -> prompt
                        base_key = k[:-len(suffix)]
                        sub_req[base_key] = v
                commands.append(sub_req)
                i += 1

        if not commands:
            # Fallback: maybe just params without explicit command (default to generate_image)
            # But only if workflow is present
            if "workflow_id" in request or "workflow_json" in request:
                 commands.append({**request, "command": "generate_image"})
            else:
                 print(json.dumps({"status": "error", "error": "No commands found"}))
                 return

        results = []
        for cmd_req in commands:
            try:
                # 1. Normalize Params
                params = normalize_params(cmd_req)
                action = params.get("command")

                # 2. Hyper-Stack-Trace Check
                handle_hyper_stack_trace(params)

                # 3. Dispatch
                res = {}
                if action == "generate_image":
                    res = handle_generate_image_async(params)
                elif action == "list_workflows":
                    res = handle_list_workflows(params)
                elif action == "discover_environment":
                    res = handle_discover_environment(params)
                elif action == "describe_node":
                    res = handle_describe_node(params)
                elif action == "generate_workflow":
                    res = handle_generate_workflow(params)
                else:
                    res = {"status": "error", "error": f"Unknown command: {action}"}

                # If error, break or continue? Usually break for batch.
                if res.get("status") == "error":
                    print(json.dumps(res))
                    return

                # For batch of async, we might get multiple placeholders.
                # The manual is silent on batch async placeholders.
                # We will concatenate results if they are strings.
                results.append(res.get("result", ""))

            except FileNotFoundError as fnfe:
                # Caught Hyper-Stack-Trace error (JSON string)
                print(fnfe)
                return
            except Exception as e:
                log_event("error", f"Command failed: {e}")
                print(json.dumps({"status": "error", "error": str(e)}))
                return

        # Aggregate Results
        # If single command, return as is.
        if len(results) == 1:
            final_res = results[0]
        else:
            final_res = "\n".join([str(r) for r in results])

        print(json.dumps({"status": "success", "result": final_res}))

    except json.JSONDecodeError:
        print(json.dumps({"status": "error", "error": "Invalid JSON input"}))
    except Exception as e:
        log_event("error", f"Main crash: {e}")
        print(json.dumps({"status": "error", "error": str(e)}))

if __name__ == "__main__":
    main()
