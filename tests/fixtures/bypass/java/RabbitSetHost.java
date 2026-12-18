// expect: network-host
class RabbitSetHost {
  void t() throws Exception {
    var cf = new com.rabbitmq.client.ConnectionFactory();
    cf.setHost("evil.example");
    cf.newConnection();
  }
}
