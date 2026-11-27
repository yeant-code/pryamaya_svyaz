import sqlite3

conn = sqlite3.connect('students.db')
conn.executescript("""
    DELETE FROM tickets;
    DELETE FROM ticket_messages;
    DELETE FROM ticket_events;
    -- чтобы нумерация обращений снова началась с №1
    DELETE FROM sqlite_sequence WHERE name IN ('tickets', 'ticket_events');
""")
conn.commit()
conn.execute('VACUUM')  # сжать файл базы
conn.close()
print('База вопросов очищена')