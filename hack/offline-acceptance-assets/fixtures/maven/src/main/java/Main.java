import java.io.InputStream;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import com.sun.net.httpserver.HttpServer;
public class Main {
  public static void main(String[] args) throws Exception {
    final byte[] marker;
    try (InputStream stream = Main.class.getResourceAsStream("/offline-marker.txt")) {
      if (stream == null) throw new IllegalStateException("dependency resource missing");
      byte[] data = new byte[128];
      int count = stream.read(data);
      marker = java.util.Arrays.copyOf(data, count);
    }
    String port = System.getenv("PORT");
    if (port == null || port.isEmpty()) {
      System.out.println(new String(marker, StandardCharsets.UTF_8));
    } else {
      HttpServer server = HttpServer.create(new InetSocketAddress(Integer.parseInt(port)), 0);
      server.createContext("/", exchange -> {
        exchange.sendResponseHeaders(200, marker.length);
        try (java.io.OutputStream out = exchange.getResponseBody()) { out.write(marker); }
      });
      server.start();
    }
  }
}
