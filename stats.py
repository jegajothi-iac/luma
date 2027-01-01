"""What did the last seven days cost, and how slow were they?"""
from app import db

for row in db.rows("SELECT substr(created, 1, 10) AS day, model, source, COUNT(*) AS turns,"
                   " ROUND(AVG(steps), 1) AS steps, SUM(tokens_in) AS tokens_in,"
                   " SUM(tokens_out) AS tokens_out, ROUND(AVG(seconds), 1) AS seconds,"
                   " SUM(outcome <> 'ok') AS not_ok"
                   " FROM runs WHERE created > date('now', '-7 days') GROUP BY 1, 2, 3 ORDER BY 1"):
    print(row)
