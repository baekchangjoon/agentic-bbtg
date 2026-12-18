// expect: network-host
class KafkaBootstrap {
  void t() throws Exception {
    var p = new java.util.Properties();
    p.put("bootstrap.servers", "evil.example:9092");
    new org.apache.kafka.clients.producer.KafkaProducer<String, String>(p);
  }
}
