"""Exit with 0 if the app in this container answers, else with an error.

The setup and update scripts run this file until the app answers.
"""
import http.client
import sys

connection = http.client.HTTPConnection("127.0.0.1", 7000, timeout=5)
connection.request("GET", "/login")
# With AUTH_ENABLED=false the app sends /login to the start page (302).
sys.exit(connection.getresponse().status not in (200, 302))
