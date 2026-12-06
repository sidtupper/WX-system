\# WX-system



Remote weather monitoring system using Raspberry Pi computers, ESP32 microcontrollers, and Ebyte E22-900T30D LoRa radios.



\## System Architecture



The system consists of three nodes:



\*\*Station\*\*

\- Raspberry Pi 4B collects weather and environmental measurements.

\- ESP32 adds UV and ambient-light measurements.

\- E22 LoRa radio transmits weather packets to the midpoint.



\*\*Midpoint\*\*

\- ESP32 receives and validates station packets.

\- Measures its LiFePO4 battery voltage.

\- Controls battery charging according to temperature.

\- Forwards weather packets to the gateway using LoRa.



\*\*Gateway\*\*

\- ESP32 receives weather packets from the midpoint.

\- Forwards packets to a Raspberry Pi using UART.

\- Raspberry Pi validates packets and makes weather observations available to WeeWX.



\## Communication



Station Pi â†’ Station ESP32 â†’ Midpoint ESP32 â†’ Gateway ESP32 â†’ Gateway Pi



The LoRa network uses fixed addressing:



| Node | Address | Channel |

|---|---|---|

| Station | 00:01 | 60 |

| Midpoint | 00:02 | 60 |

| Gateway | 00:03 | 60 |



Radios: Ebyte E22-900T30D.



Weather packets contain 14 comma-separated fields and a CRC16-MODBUS checksum calculated over the payload, excluding the leading `@`.



\## Repository Structure



\- `station/` â€” Station Raspberry Pi software, ESP32 firmware, and hardware schematics.

\- `midpoint/` â€” Midpoint ESP32 firmware and hardware schematics.

\- `gateway/` â€” Gateway Raspberry Pi software, ESP32 firmware, and hardware schematics.

\- `tests/` â€” Communication and hardware diagnostic programs.

\- `docs/` â€” System documentation.



\## Firmware



ESP32 sketches are developed using the Arduino IDE with the ESP32 Dev Module board configuration.



Production firmware uses direct UART communication with the E22 radios.



\## Gateway



The gateway Raspberry Pi receives weather packets through `/dev/serial0` at 9600 baud.



`gateway.py` validates received packets and writes the latest valid observations to:



`/var/tmp/gateway\_latest.json`



This file is intended for consumption by WeeWX.



\## Verification



On November 21, 2026, the complete communication chain was successfully tested.



The gateway Raspberry Pi received valid 14-field weather packets, and `test\_gateway\_uart.py` confirmed successful CRC validation.



The midpoint battery ADC was calibrated against a digital multimeter.



\## Project Status



End-to-end communication verified.


## Persistent Gateway Alarm System

The gateway monitors station equipment and communications using
`gateway/wx_alarms.py`.

Alarms are evaluated on each validated weather packet, independently
of WeeWX. Alarm state and notification history are stored in SQLite:

    /home/pi/wx-alarm-data/alarms.sqlite3

Alarm states survive gateway service restarts.

### Alarm thresholds

| Condition | Activation | Recovery |
|---|---|---|
| Station battery low | Below 11.8 V | Above 12.2 V |
| Midpoint battery low | Below 3.0 V | Above 3.2 V |
| Midpoint battery reading invalid | Outside 2.0–3.7 V | Within 2.0–3.7 V |
| Cabinet temperature high | Above 45 C | Below 40 C |
| Cabinet temperature low | Below -10 C | Above -5 C |
| Communications lost | No valid packet for 1800 seconds | Three valid packets |

Thresholds are initial engineering settings and should be reviewed
before field deployment.

Alarms activate after three consecutive abnormal observations and
clear after three consecutive recovery observations.

Activation and recovery thresholds provide hysteresis, preventing
repeated alarms when measurements fluctuate near a threshold.

A measurement outside the valid midpoint battery voltage range is
treated as a sensor/measurement fault rather than a low-battery alarm.

### Email notifications

Alarm notifications are sent through HostPapa SMTP.

| Setting | Value |
|---|---|
| SMTP server | mail.sidtupper.ca |
| SMTP port | 465 |
| Security | SSL/TLS |
| Sender | wx-alert@sidtupper.ca |
| Recipient | sid@sidtupper.ca |

The gateway sends one START email when an alarm activates and,
when enabled, one RECOVERY email when the alarm clears.

No periodic reminder emails are sent.

Failed notifications are retained in SQLite for retry. SMTP acceptance
does not guarantee final inbox delivery or absolute exactly-once delivery.

### SMTP credentials

SMTP credentials are stored outside the Git repository in:

    /etc/wx-gateway-email.conf

The file is owned by root with permissions 600.

Required environment variables:

    WX_SMTP_HOST
    WX_SMTP_USERNAME
    WX_SMTP_PASSWORD
    WX_SMTP_FROM
    WX_SMTP_TO

Never commit the credentials file, mailbox password, or alarm SQLite
database to GitHub.

### Gateway service

The gateway runs under systemd as `wx-gateway.service`.

Its service override is located at:

    /etc/systemd/system/wx-gateway.service.d/override.conf

Production alarm options include:

    --email-enable
    --smtp-port 465
    --alarm-email-recovery
    --low-relay-battery 3.0

The service also loads the protected SMTP environment file.

### Verification

On December 6, 2026, the persistent alarm manager passed five
automated tests covering activation, hysteresis, persistence, email
retries, invalid measurements, and communications loss.

A live midpoint battery-switch test confirmed:

- Alarm activation after consecutive invalid readings.
- START email delivered through HostPapa.
- Alarm recovery after valid battery readings resumed.
- RECOVERY email delivered through HostPapa.
- Persistent alarm state across gateway service restarts.

The live test used a 30-second weather packet interval. The normal
field interval is 10 minutes.

### Useful diagnostic commands

    systemctl status wx-gateway
    journalctl -u wx-gateway -n 30 --no-pager

To run the automated tests:

    cd /home/pi/WX-system/gateway
    /home/pi/env/bin/python -m unittest -v test_wx_alarms

The alarm database contains operational state and must not be replaced
during routine software updates.



Project Status

Completed

End-to-end LoRa communications between station, midpoint and gateway.

Gateway UART reception and CRC16-MODBUS validation.

Gateway integration with WeeWX, including SQLite weather archiving and Apache web reporting.

Gateway communications endurance test (28 hours).

Persistent gateway alarm manager with hysteresis, SQLite state storage, and HostPapa email notifications.

Live alarm activation and recovery email tests.

Remaining before March 2027 deployment

Verify unattended battery-only operation, particularly midpoint solar charging and power consumption.

Confirm archiving of cabinet temperature and station/midpoint battery voltages.

Modify the station ESP32 enclosure to manage condensation and protect the electronics.

Complete field deployment and end-to-end testing under actual operating conditions.
