# Microtrap Digital

Microtrap Digital registers water samples, operates an AI Thinker ESP32-CAM and a separate ESP32 pump controller, stores original evidence photographs, and generates A4 water sample screening reports. It can screen new captures automatically when an evaluated detector is running.

## Run locally

Use Python 3.12 or a compatible Python 3 release.

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
flask --app app auth create-user technician --role technician --machine MT-001
python app.py
```

Open `http://localhost:8000`. The CLI creates the first technician account and prompts for a password of at least 12 characters. Repeat `--machine` to assign multiple cameras, or use `flask --app app auth assign-machine USERNAME MACHINE_ID` later.

Researchers select **Create account**, then enter their Machine ID under **Settings → Request machine access**. The technician signs in and opens **User Management** to approve the request for an assigned machine. Public sign-up always creates a researcher account. Technicians can also manage training datasets and register evaluated model candidates. The public dashboard displays camera connectivity. Camera controls, images, reports and research records require an approved machine assignment.

To provision a technician who can manage all current and future cameras, set `PUBLIC_BASE_URL` to the application's HTTPS origin and run the following against the target database. Share the one-time link privately with the account owner. The link expires in one hour.

```sh
flask --app app auth provision-technician USERNAME --recovery-email OWNER_EMAIL --machine MT-001
```

1. Register a water test as a draft or complete it after entering the sample details. Drafts receive a permanent sample ID.
2. From the test record, open **Capture evidence**. The camera page preselects that machine and sample.
3. Start the preview, adjust the flashlight, and capture a photograph. Check **Camera responses** for confirmation.
4. Complete the water test, then open **Prepare report**. Edit the narrative and generate the PDF. Each generated report retains its own PDF, reference, and evidence snapshot. Open the PDF to print it or download it from **Reports**.

## Existing Render service

Use the existing `microtrap-digital` web service and its repository. The build and start commands are in [render.yaml](render.yaml). Keep **one Gunicorn worker** for the in-memory preview cache. The worker supports concurrent requests using four threads.

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | PostgreSQL connection string for durable cloud storage. `postgres://`, `postgresql://` and `postgresql+psycopg://` URLs work with Psycopg 3. Locally the default is `instance/microtrap.sqlite3`. |
| `ANTHROPIC_API_KEY` | Server-side secret that enables automatic Claude visual observations for new captures. |
| `ANTHROPIC_LAB_MODEL` | Optional Claude model ID for the capture reports. Defaults to `claude-haiku-4-5-20251001`. |
| `SECRET_KEY` | Stable random secret for signed sessions. Set this on Render and keep it out of source control. The app generates a temporary process secret if unset. |
| `PUBLIC_BASE_URL` | HTTPS origin used in password setup and reset links. Defaults to the Render service's external URL. |
| `RESEND_API_KEY` | Resend API key for password reset email. Store it as a secret. |
| `PASSWORD_RESET_FROM` | Sender address authorized by Resend. |
| `PROTOTYPE_DEVICE_API` | Enabled by default for Machine ID-only firmware. Set to `0` to disable the prototype device endpoints. |
| `SESSION_COOKIE_SECURE` | Defaults to enabled on Render and disabled for local HTTP. Set to `1` for other HTTPS deployments. |
| `PORT` | HTTP port. Render provides this variable. The local default is 8000. |

Create the first technician against the target database using the CLI on a trusted machine with database access. On Render, set a persistent database URL to enable account registration. The app creates missing tables at startup, including the machine access request table. Take a database backup before deploying future schema changes. The previous connectivity prototype kept only device state in memory. An existing camera reappears on its next heartbeat.

With email configured, **Forgot password** sends a one-time link to the recovery email saved for the entered username. Links expire after 30 minutes. Resetting the password signs the account out of existing sessions. [Resend email API](https://resend.com/docs/api-reference/emails/send-email)

PostgreSQL stores original evidence JPEGs, generated PDFs, uploaded training images, and their metadata. This keeps records and files together across Render restarts and backups. Storage use grows with every original, training upload, and report version. Include those files when sizing and backing up the database. Preview uses a bounded in-memory cache with one frame per active machine. The app discards preview frames after nine seconds and never adds them to a report. If the cloud storage allocation is limited, use it with a small prototype workload.

Both boards announce their connection through the same machine-ID heartbeat. The existing camera paths use prototype communication with certificate verification disabled. Anyone able to impersonate a Machine ID can falsify prototype traffic. The pump controller uses certificate-verified HTTPS and a separate device credential for its optional web controls.

## Main ESP32 and ESP32-CAM Wi-Fi setup

Use a classic ESP32 development board with the Arduino ESP32 core, ArduinoJson 7, Keypad, WiFiManager, and LiquidCrystal_I2C. The firmware detects a 16×2 I²C LCD at `0x27` or `0x3F` and uses active-high relay inputs. If the LCD fails to respond, the main ESP32 retries while the pumps are stopped. The serial log at 115200 baud reports the detected address.

| Component | Connection |
| --- | --- |
| Keypad ribbon pins 1–4 | GPIO 13, 14, 26, 4 |
| Keypad ribbon pins 5–8 | GPIO 18, 19, 23, 25 |
| LCD SDA / SCL | GPIO 21 / 22 |
| LCD VCC / GND | Rated 5 V supply / ground |
| Relay IN1 / IN2 | GPIO 32 / 33 through 3.3 V-compatible inputs |
| Relay VCC / GND | Rated 5 V supply / ground |
| Future buzzer signal | GPIO 27, reserved |

The keypad map matches the tested ribbon wiring and uses 50 ms debounce. GPIO 16 and 17 are unused. For an LCD backpack with pull-ups to 5 V, put a bidirectional level shifter on SDA and SCL. Connect each low-voltage DC pump to its own normally open relay channel and a suitably rated pump supply. Confirm the relay's motor load rating and add protection suitable for the pump. Check with the pumps disconnected that the outputs stay off during reset and that only the selected channel energizes. Use suitable hardware pull-downs or a relay driver that holds both active-high inputs low while the ESP32 GPIO pins are high impedance.

1. Compile and upload `firmware/MainController` to the main board as `esp32:esp32:esp32`. Upload `firmware/MicrotrapDigital` to the camera as `esp32:esp32:esp32cam`.
2. Configure each board in its own WiFiManager portal. Join **Microtrap-Setup** for the main controller and **Microtrap-Digital** for the camera. Both hotspots use **12345678**. Open `http://192.168.4.1` in each portal and enter the 2.4 GHz network and the same machine ID on both boards. Send **W** in either board's Serial Monitor at 115200 baud to reopen setup.
3. Both boards appear under **Connected devices** after Wi-Fi setup. For optional web pump control, send **P** in the main board's Serial Monitor, open the **Pair controller** link, and confirm it while signed in. The link expires after ten minutes.
4. Use **Start pump 1**, **Start pump 2**, or **Stop pumps** under the dashboard's **Pump controls**. On the keypad, **1** and **2** select a pump, **\*** starts it, and **#** or **0** stops pumping. The firmware keeps one pump active at a time, limits each run to 10 seconds, and turns both outputs off on Wi-Fi disconnect and reconnect. A web-started pump also stops after 8 seconds without server contact.
5. **C** requests a capture independently of pumping. **5** turns the camera flashlight on and **6** turns it off. These keypad commands require both boards online in Render. To attach keypad captures to a water test, select the test on the Live Camera page and choose **Use selected water test on keypad**. The LCD displays the screening result from the evaluated detector when available. **None detected** refers to the screened image.

## ESP32-CAM setup and hardware check

Use the Arduino ESP32 core, WiFiManager, and ArduinoJson 7. The firmware was compiled with ESP32 Arduino core 3.3.10, WiFiManager 2.0.17, and ArduinoJson 7.4.3.

```sh
arduino-cli compile --fqbn esp32:esp32:esp32cam firmware/MicrotrapDigital
arduino-cli upload --fqbn esp32:esp32:esp32cam -p /dev/ttyUSB0 firmware/MicrotrapDigital
```

Adapt the port to the connected board. Use a stable 5 V supply and 3.3 V serial logic. As required by your programmer, hold GPIO 0 low at reset to enter flashing mode, then release GPIO 0 and reset to run the camera. GPIO 4 drives the flashlight. The sketch does not initialize a microSD card.

- Make sure the updated backend is available at the existing Render URL before testing new camera controls. The previous heartbeat payload remains accepted and continues to populate camera status during the transition.
- The first boot after a Wi-Fi setup version change opens WiFiManager. Join **Microtrap-Digital** with password **12345678** and open `http://192.168.4.1`. Select a 2.4 GHz network with internet access, leave the network password blank for open Wi-Fi, and save your Machine ID. The default is **MT-001**.
- After a successful save, the board uses the saved network on subsequent boots. Press reset and send **W** in Serial Monitor at **115200 baud** as soon as **Trying saved Wi-Fi** appears. The board accepts **W** during this connection attempt and opens the portal automatically if it cannot join the saved network within 15 seconds. If the portal closes without a connection, the firmware retries its saved Wi-Fi without rebooting.
- In Serial Monitor, **Wi-Fi connected** confirms the board joined a local network. **Render heartbeat accepted** confirms the cloud received it. If only Wi-Fi connects, try an internet-enabled 2.4 GHz phone hotspot. Public networks that require a browser sign-in can block the board's Render requests.
- The flashlight can respond even when the image sensor fails to initialize. The firmware retries sensor initialization every 15 seconds during normal operation. If **Camera hardware unavailable** persists, check Serial Monitor for **Camera initialization failed** and its error code.
- Open **Live Camera** and confirm that the assigned camera is online and ready. The browser starts the contrast-enhanced preview automatically. Camera firmware can attempt a fresh 320 × 240 JPEG every 100 ms while a viewer is present. The browser checks for a new frame every 400 ms. Actual frame timing depends on the camera, Wi-Fi, and Render. Use **Screen water sample** to capture a separate full-resolution image.
- Use keypad **5** and **6** to turn the camera flashlight on and off. The firmware turns the light off after 20 seconds or when Wi-Fi disconnects.
- Capture into a registered sample. Confirm the command completes, the gallery downloads the original JPEG, and the generated PDF embeds the same image. Evidence capture uses 1600 × 1200 with PSRAM and 640 × 480 otherwise.
- Restart the camera. Check that Wi-Fi and Machine ID persist and that the open page recovers to fresh frames. Closing or hiding the page lets automatic preview uploads expire. For a lost upload confirmation, the server accepts a retry of the same capture ID without creating a duplicate.

## Camera API contract

Device requests originate from the board. The researcher’s browser never connects directly to the ESP32-CAM.

| Request | Device data |
| --- | --- |
| `POST /api/heartbeat` | JSON `machine_id`, `role: "camera"`, `camera_ready`. Updated firmware also sends `protocol: 1`, `flashlight`, and the acknowledged `preview_token`. The updated response includes `command: null` or a command with `id`, `action` and `ttl_ms`. |
| `POST /api/heartbeat` | The main board sends `machine_id` and `role: "controller"` to announce its connection. |
| `POST /api/device/cameras/{machine}/commands/{id}/result` | JSON `status: "completed"` or `"failed"` and an optional short `message`. |
| `POST /api/device/cameras/{machine}/preview/{token}` | QVGA JPEG with `Content-Type: image/jpeg`. The token is the acknowledged start-preview command ID. |
| `POST /api/device/cameras/{machine}/captures/{id}` | Original JPEG with `Content-Type: image/jpeg`. A successful upload completes the capture command and uses its saved sample association. |

The server records the image receipt timestamp in UTC. The camera journals the last attempted command ID so a reboot does not rerun an ambiguous capture or flashlight command.

## AI detection and technician workflow

When the Anthropic key is configured, each new capture also queues an automatic lab report. The worker sends the captured JPEG to Claude for limited visual observations and a suggested crop. Microtrap makes the lab-style detail image from the original pixels and labels it as digitally enlarged. Use the **Lab report** link in Live Camera or **Reports** to download the PDF. It includes the original, the crop, and the observations. Generated water-test reports include completed lab observations and enlarged crops for their associated photos. The original remains available separately. The report assigns no physical scale or polymer identity to the enlargement.

The automatic lab report works independently of the evaluated particle detector described below. Processing only applies to new captures and uses the configured Anthropic account.

**Screen water sample** saves the original and queues screening automatically. **AI Analysis** shows each capture's status, then displays numbered boxes, class counts and detector scores when the worker finishes. Earlier captures can be queued from their analysis page. Reports include completed findings per photograph, since several views of one membrane can overlap.

The project does not bundle a validated detector. Check model permissions and evaluate on held-out Microtrap membrane photographs taken under the same magnification and lighting, including clean membranes. MP-Detect publishes a compatible ONNX artifact and example bright-light and fluorescence micrographs. Compatibility with the runtime does not establish suitability for this camera or confirm polymer composition. [MP-Detect](https://github.com/Joal0816/Mp-Detect) · [YOLO-guided microscopy study](https://pubs.rsc.org/ay/articlelanding/2026/ay/d6ay00142d)

1. In **AI Training Studio**, create a dataset for an assigned machine and specify the particle categories. Add JPEG or PNG files or import evidence photographs. Keep images from the same sample or source in the same split. Use independently acquired test samples.
2. Draw and review boxes. Save an empty review for a verified clean membrane. Export the reviewed images and their labels as a YOLO ZIP. The archive needs reviewed images in both train and validation splits.
3. Unzip the dataset on a local GPU, Google Colab, or another external training system. Check the license of the model and training dependency. Install Ultralytics 8.4 or a compatible release in the GPU environment. Use a trusted local detector checkpoint. [Ultralytics training](https://docs.ultralytics.com/modes/train/) · [Evaluation](https://docs.ultralytics.com/modes/val/)
4. Run training and validation with the script below. Include `--test` when the export contains a held-out test split. The script records measured overall and per-class metrics and exports an ONNX artifact. Keep untrusted weight files outside the web service.

```sh
python training/train.py --base-model /path/to/trusted-model.pt \
  --dataset /path/to/expanded-dataset/dataset.yaml --version membrane-v1 \
  --epochs 50 --image-size 640 --batch-size 8 --test
```

Register the evaluated candidate in the studio with its provenance, license, input size, ONNX SHA-256 digest, and the script’s `metrics.json`. The worker uses a float32, fixed-size, batch-one Ultralytics detection export with raw output shaped `[1, 4 + class count, candidates]`. Conventional YOLOv8 and YOLO11 exports support this format. Model classes must match the registered dataset in order. Keep the ONNX file on the trusted inference computer.

On that computer, set `DATABASE_URL` to the same workspace database. For a computer outside Render, use the database's external URL with TLS verification. Keep the URL private. Install the optional runtime and start the worker using the registered model version and a threshold selected during validation.

```sh
pip install -r requirements-analysis.txt
flask --app app analysis work /path/to/best.onnx --version YOUR_MODEL_VERSION --threshold YOUR_VALIDATED_THRESHOLD
```

Leave the worker running while collecting samples. It claims queued captures for the machine assigned to the model's dataset and saves results back to the workspace. The ESP32-CAM and free Render web service continue to use their existing workloads. If the worker is stopped or an evaluated model is unavailable, captures remain queued.

Existing datasets can be imported from a YOLO ZIP with a root `dataset.yaml` or `data.yaml`, matching class order, images under `images/{train,val,test}`, and corresponding `labels/{train,val,test}` text files. Import allows up to 100 images and 50 MiB of uncompressed content. An optional `groups.json` maps archive image paths to source-group names. The studio exports this manifest. Assign source groups before import when multiple filenames represent the same sample. The studio treats an empty label file as a reviewed negative example and a missing label file as an image awaiting review.

## Verify

```sh
python -m unittest discover -s tests -v
python -m compileall -q app.py models.py report_generator.py routes training
node --check static/app.js
node --check static/camera.js
node --check static/annotation.js
```

The API tests use a temporary SQLite database by default and send test JPEGs using the firmware contract. Set `MICROTRAP_TEST_DATABASE_URL` to a PostgreSQL database where the test user can create a temporary schema to run the same suite against PostgreSQL. Physical checks are listed above.
