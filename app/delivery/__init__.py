"""Package init — expose the delivery entrypoint."""
from app.delivery.deliver import DeliveryReport, deliver_message

__all__ = ["DeliveryReport", "deliver_message"]
