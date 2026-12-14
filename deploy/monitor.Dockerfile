# Image for the monitor containers (flow, chain): the bot image plus the Anthropic SDK,
# used for the optional Claude commentary on alerts (ANTHROPIC_API_KEY in .env).
FROM freqtradeorg/freqtrade:stable
RUN pip install --no-cache-dir --user "anthropic>=2,<3"
