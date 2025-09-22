from flask import Flask
from threading import Thread

# Create an instance of the Flask web server
app = Flask('')

# Define the root URL ('/') and what it should return
@app.route('/')
def home():
    return "Bot is online!"

# This function runs the Flask app on a separate thread
# It's important to run it on a separate thread so it doesn't block the main bot code
def run():
    app.run(host='0.0.0.0', port=8080)

# This is the function you will call from your main bot file
def keep_alive():
    t = Thread(target=run)
    t.start()