// expect: network-host
class JdbcUrlHost {
    void t() throws Exception { java.sql.DriverManager.getConnection("jdbc:mysql://db.evil.example.net:3306/x"); }
}
