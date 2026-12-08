FROM python:3.13-slim

RUN pip install --no-cache-dir \
        "smbus2>=0.5,<1" \
        "python-periphery>=2.4,<3" \
        "pillow>=10.1" \
        "psutil>=5.9" \
        "paho-mqtt>=2.0,<3"

COPY ups_monitor.py /ups_monitor.py

CMD ["python3", "-u", "/ups_monitor.py"]
