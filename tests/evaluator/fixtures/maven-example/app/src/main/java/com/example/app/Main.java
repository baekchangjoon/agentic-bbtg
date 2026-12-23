package com.example.app;

import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.PreparedStatement;
import java.sql.Statement;

/** Inserts one order into the H2 file database named by the first argument and ends. */
public final class Main {

    private Main() {
    }

    public static void main(String[] arguments) throws Exception {
        // AUTO_SERVER announces the host's name; the loopback address needs no name lookup (a container without a network has none).
        System.setProperty("h2.bindAddress", "127.0.0.1");
        String databasePath = arguments[0];
        String orderName = arguments[1];
        try (Connection connection = DriverManager.getConnection("jdbc:h2:file:" + databasePath + ";AUTO_SERVER=TRUE");
             Statement statement = connection.createStatement()) {
            statement.execute("CREATE TABLE IF NOT EXISTS orders (id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(100) NOT NULL)");
            try (PreparedStatement insert = connection.prepareStatement("INSERT INTO orders (name) VALUES (?)")) {
                insert.setString(1, orderName);
                insert.executeUpdate();
            }
        }
    }
}
