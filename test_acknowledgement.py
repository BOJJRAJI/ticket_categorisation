def acknowledgement_reply(message):
    return (
        "Hi, thank you for bringing this to our attention. "
        "We have received your concern and will review the details. "
        f"{message} "
        "We will share an update once the required information "
        "has been verified."
    )


reply = acknowledgement_reply(
    "Please share the relevant Evaluation ID so that we can investigate your concern."
)

print("Generated acknowledgement:")
print(reply)