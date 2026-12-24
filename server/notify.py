#!/usr/bin/env python3
"""
Customer notifications for step 4 — delivery alert and thank-you.

Ken's contact principles govern everything here:
- Contact is only ever about the customer's own film.
- Never blast customers; never sell or share their email addresses.
- The delivery alert goes out ONCE, when the film is ready, and says
  only that, with the private link.
- The thank-you exists only because the customer tapped "I love it!",
  and its wording is identical on the film page, in text, and in email.

Channels:
- Email goes through mailer.py (Resend). Without RESEND_API_KEY every
  send is a clean no-op, and the composed copy + outcome are logged
  into the order record — so locally, alerts are PRODUCED and LOGGED,
  never actually sent.
- Text is a stub adapter (StubTexter): it composes the exact message
  and logs it, but sends nothing — no texting provider is connected,
  and orders do not collect a phone number yet, so a text can only be
  produced when an order carries one. The stub keeps the channel shape
  so a real provider is a config swap later.
"""
import mailer


class StubTexter:
    """Text-message adapter stub. Composes and logs; never sends."""

    name = "stub-text"

    def send_text(self, to_phone, body):
        if not to_phone:
            return {
                "sent": False,
                "status": "not_produced_no_phone_on_order",
                "provider": self.name,
                "body": body,
                "detail": "Orders do not collect a phone number yet; "
                          "the text is composed and logged only.",
            }
        return {
            "sent": False,
            "status": "stubbed_not_sent",
            "provider": self.name,
            "to": to_phone,
            "body": body,
            "detail": "No texting provider is connected in this build; "
                      "the text is composed and logged only.",
        }


TEXTER = StubTexter()


def produce_delivery_alert(record, film_url):
    """Produce the one delivery alert for a ready film and return the
    log block stored on the order record. Email is the channel (Ken's
    spec recommendation: email first; text only if the customer chose
    text delivery — and never both)."""
    email_result = mailer.send_delivery_alert(record, film_url)
    text_result = TEXTER.send_text(record["customer"].get("phone"),
                                   mailer.delivery_text_copy(film_url))
    return {
        "channel": "email",
        "email": email_result,
        "text": text_result,
    }


def produce_thank_you(record, coupon, good_through_label, use_coupon_url):
    """Produce the thank-you (email via mailer; text via the stub) after
    an 'I love it!' tap, and return the log block for the order record.
    The wording is the same on every channel and on the film page."""
    email_result = mailer.send_thank_you(record, coupon,
                                         good_through_label, use_coupon_url)
    _, text_body = mailer.thank_you_copy(coupon, good_through_label,
                                         use_coupon_url)
    text_result = TEXTER.send_text(record["customer"].get("phone"), text_body)
    return {
        "email": email_result,
        "text": text_result,
    }
