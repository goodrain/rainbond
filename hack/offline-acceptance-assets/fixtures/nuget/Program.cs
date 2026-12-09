string port = System.Environment.GetEnvironmentVariable("PORT");
if (string.IsNullOrEmpty(port)) {
    System.Console.WriteLine(OfflineFixture.Marker);
} else {
    using var listener = new System.Net.HttpListener();
    listener.Prefixes.Add("http://*:" + port + "/");
    listener.Start();
    while (true) {
        var request = listener.GetContext();
        byte[] body = System.Text.Encoding.UTF8.GetBytes(OfflineFixture.Marker);
        request.Response.ContentLength64 = body.Length;
        request.Response.OutputStream.Write(body, 0, body.Length);
        request.Response.Close();
    }
}
